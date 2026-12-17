package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encryption"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/envelope"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/v2/pkg/gincommon"
)

// runNestingCheck runs a real Unwrap and then a real DecryptBatch through the public transit client
// against a local HTTP server, and reports the series platform_encryption_operations_total and
// platform_encryption_duration_seconds hold. Unwrap decrypts the wrapped key through DecryptBatch; a
// public call is counted once, whatever it calls inside (LLD-GAP 27), so the unwrap must appear once
// and its inner decrypt_batch not at all, while the direct DecryptBatch appears once. python-probe's
// nesting-check must report the same; compare.py checks both against the fixture.
func runNestingCheck(args []string) error {
	if len(args) != 1 {
		return fmt.Errorf("usage: encryption-probe nesting-check <cases.json>")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Token      string `json:"token"`
		Tenant     string `json:"tenant"`
		Purpose    string `json:"purpose"`
		Table      string `json:"table"`
		Row        string `json:"row"`
		Template   string `json:"template"`
		Mount      string `json:"mount"`
		WrappedKey string `json:"wrapped_key"`
		DataKeyB64 string `json:"data_key_b64"`
		TokenText  string `json:"token_text"`
		Plaintext  string `json:"plaintext_b64"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	if err := os.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "none"); err != nil {
		return err
	}
	_ = gincommon.ObservabilityMiddlewares(gincommon.Config{ServiceName: "interop-probe", Domain: "iam", Environment: "test"})
	if ws := encryption.InitMetrics(); len(ws) != 0 {
		return fmt.Errorf("metrics registration warnings: %v", ws)
	}

	// The first decrypt answers with the data key (the Unwrap), the second with the plaintext.
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		pt := doc.DataKeyB64
		if calls.Add(1) > 1 {
			pt = doc.Plaintext
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":{"batch_results":[{"plaintext":"` + pt + `"}]}}`))
	}))
	defer srv.Close()

	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("nesting-check-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte(doc.Token), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()

	c, err := transit.New(transit.Config{
		Addr: srv.URL, Mount: doc.Mount, TokenFile: tokenFile, Environment: "local", Retries: -1,
		KeyTemplates: map[keys.Purpose]string{keys.Purpose(doc.Purpose): doc.Template},
	})
	if err != nil {
		return err
	}
	b, err := keys.NewBinding(uuid.MustParse(doc.Tenant), keys.Purpose(doc.Purpose), doc.Table, uuid.MustParse(doc.Row))
	if err != nil {
		return err
	}
	ctx := context.Background()
	dk, err := envelope.Unwrap(ctx, c, b, keys.WrappedKey(doc.WrappedKey))
	if err != nil {
		return fmt.Errorf("unwrap: %w", err)
	}
	dk.Close()
	res, err := c.DecryptBatch(ctx, []keys.DecryptItem{{Binding: b, Ciphertext: doc.TokenText}})
	if err != nil || len(res) != 1 || res[0].Err != nil {
		return fmt.Errorf("decrypt_batch did not succeed: %v", err)
	}

	mfs, err := gincommon.MetricsGatherer().Gather()
	if err != nil {
		return fmt.Errorf("gathering metrics: %w", err)
	}
	operations := map[string]int{}
	durations := map[string]int{}
	for _, mf := range mfs {
		for _, m := range mf.GetMetric() {
			labels := map[string]string{}
			for _, lp := range m.GetLabel() {
				labels[lp.GetName()] = lp.GetValue()
			}
			switch mf.GetName() {
			case "platform_encryption_operations_total":
				operations[strings.Join([]string{labels["operation"], labels["outcome"], labels["reason"]}, "|")] = int(m.GetCounter().GetValue())
			case "platform_encryption_duration_seconds":
				durations[labels["operation"]] = int(m.GetHistogram().GetSampleCount())
			}
		}
	}
	return printJSON(map[string]any{
		"language":   "go",
		"check":      "nesting-check",
		"operations": operations,
		"durations":  durations,
	})
}
