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
	"sync"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encerr"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

// observed is one recorded OpenBao answer of platform-encryption's classifier testdata.
type observed struct {
	Status   int      `json:"status"`
	Messages []string `json:"messages"`
	Item     bool     `json:"item"`
	KeyRead  bool     `json:"key_read"`
	SeenIn   []string `json:"seen_in"`
}

// runClassifyCheck replays every recorded OpenBao decrypt answer (the observed-errors testdata of
// the platform-encryption checkout) against a local HTTP stub through the PUBLIC transit client
// and reports how the library classified it: the bounded reason and whether it is retryable. The
// Python probe's classify-check must report the same list. Key-read answers are skipped (the Python
// library has no key read), as are non-decrypt answers (datakey, hmac, delete) the Python library
// does not make; the entries that a decrypt call can meet are replayed.
func runClassifyCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("classify-check requires the observed-errors JSON file")
	}
	data, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Entries []observed `json:"entries"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		return err
	}

	var mu sync.Mutex
	var cur observed
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		mu.Lock()
		e := cur
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(e.Status)
		if e.Item {
			msg := ""
			if len(e.Messages) > 0 {
				msg = e.Messages[0]
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"batch_results": []map[string]any{{"error": msg}}}})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"errors": e.Messages})
	}))
	defer srv.Close()

	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("classify-check-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte("s.fixture"), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()
	c, err := transit.New(transit.Config{
		Addr: srv.URL, Mount: "transit", TokenFile: tokenFile, Environment: "local", Retries: -1,
		KeyTemplates: map[keys.Purpose]string{keys.PurposeDocuments: "tender-document-{tenant_id}"},
	})
	if err != nil {
		return err
	}
	b, err := keys.NewBinding(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), keys.PurposeDocuments, "document_version", uuid.MustParse("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"))
	if err != nil {
		return err
	}

	out := make([]map[string]any, 0, len(doc.Entries))
	for _, e := range doc.Entries {
		if e.KeyRead || !decryptAnswer(e) {
			continue
		}
		mu.Lock()
		cur = e
		mu.Unlock()
		res, err := c.DecryptBatch(context.Background(), []keys.DecryptItem{{Binding: b, Ciphertext: "vault:v1:AAAA"}})
		if err == nil && len(res) == 1 {
			err = res[0].Err
		}
		out = append(out, map[string]any{
			"name":      name(e),
			"status":    e.Status,
			"item":      e.Item,
			"reason":    class(err),
			"retryable": err != nil && encerr.Retryable(err),
		})
	}
	return printJSON(map[string]any{
		"language": "go",
		"check":    "classify-check",
		"protocol": "platform-encryption v1",
		"entries":  out,
	})
}

func name(e observed) string {
	if len(e.SeenIn) > 0 {
		return e.SeenIn[0]
	}
	return fmt.Sprintf("%d %s", e.Status, strings.Join(e.Messages, "|"))
}

// decryptAnswer is true for the recorded answers a decrypt call can receive: those that are not
// the answers of other operations (datakey, hmac, policy deletion, encrypt) by their name.
func decryptAnswer(e observed) bool {
	for _, s := range e.SeenIn {
		for _, other := range []string{"datakey-", "delete-", "hmac-", "encrypt-", "config-", "runtime-backup"} {
			if strings.HasPrefix(s, other) {
				return false
			}
		}
	}
	return true
}
