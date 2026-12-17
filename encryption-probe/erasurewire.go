package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/erasure"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

type erasureWireRecord struct {
	Purpose string `json:"purpose"`
	Mutate  string `json:"mutate"`
}

type erasureWireScenario struct {
	Name    string              `json:"name"`
	Op      string              `json:"op"` // destroy | reapply | exists
	Mount   string              `json:"mount"`
	Tenant  string              `json:"tenant"`
	Retries *int                `json:"retries"`
	Records []erasureWireRecord `json:"records"`
	Script  []wireResponse      `json:"script"`
}

// runErasureWireCheck sends the erasure Destroyer's calls (destroy, reapply, exists) through the PUBLIC erasure
// package to a real local HTTP server that plays scripted answers, and reports the requests that arrived, each
// key's outcome and how the call ended. The Python probe must report the same list;
// fixtures/encryption_erasure_wire_cases.json says what each must be.
func runErasureWireCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("erasure-wire-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Token        string            `json:"token"`
		Templates    map[string]string `json:"templates"`
		IDs          map[string]string `json:"ids"`
		AuthorizedBy string            `json:"authorized_by"`
		ApprovedAt   string            `json:"approved_at"`
		ConfirmedAt  string            `json:"confirmed_at"`
		Scenarios    []erasureWireScenario
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	var top struct {
		Scenarios []erasureWireScenario `json:"scenarios"`
	}
	if err := json.Unmarshal(raw, &top); err != nil {
		return err
	}
	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("erasure-wire-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte(doc.Token), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()

	out := make([]map[string]any, 0, len(top.Scenarios))
	for _, sc := range top.Scenarios {
		entry, err := runErasureWireScenario(sc, doc.Token, doc.Templates, doc.IDs, doc.AuthorizedBy, doc.ApprovedAt, doc.ConfirmedAt, tokenFile)
		if err != nil {
			return fmt.Errorf("%s: %w", sc.Name, err)
		}
		out = append(out, entry)
	}
	return printJSON(map[string]any{
		"language": "go", "check": "erasure-wire-check", "protocol": "platform-encryption v1", "scenarios": out,
	})
}

func runErasureWireScenario(sc erasureWireScenario, token string, templates, ids map[string]string, authorizedBy, approvedAt, confirmedAt, tokenFile string) (map[string]any, error) {
	srv := newScriptServer(sc.Script, token)
	defer srv.Close()
	tpls := map[keys.Purpose]string{}
	for p, t := range templates {
		tpls[keys.Purpose(p)] = t
	}
	retries := 0
	if sc.Retries != nil {
		retries = *sc.Retries
		if retries == 0 {
			retries = -1
		}
	}
	d, err := erasure.New(erasure.Config{
		Addr: srv.URL, Mount: sc.Mount, TokenFile: tokenFile, Environment: "local",
		Retries: retries, KeyTemplates: tpls,
	})
	if err != nil {
		return nil, err
	}
	tenant := uuid.MustParse(sc.Tenant)
	approved, _ := time.Parse(time.RFC3339, approvedAt)
	confirmed, _ := time.Parse(time.RFC3339, confirmedAt)
	// The key names a record must carry are the Destroyer's own, for the scenario's tenant (a zero tenant has none:
	// the records then name the fixture's tenant, and the call is refused for the zero tenant before them).
	names := d.KeyNames(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"))
	var records []erasure.RegisterRecord
	for _, r := range sc.Records {
		rec := erasure.RegisterRecord{
			ID: uuid.MustParse(ids[r.Purpose]), Tenant: uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), Purpose: keys.Purpose(r.Purpose),
			KeyName: names[keys.Purpose(r.Purpose)], Operation: "destroy", Reason: "tenant_departure",
			AuthorizedBy: uuid.MustParse(authorizedBy), ApprovedAt: approved,
		}
		if sc.Op == "reapply" && r.Mutate != "unconfirmed" {
			rec.ConfirmedAt = confirmed
		}
		switch r.Mutate {
		case "key_name":
			rec.KeyName = "tender-erasure-other"
		case "operation":
			rec.Operation = "delete"
		case "future":
			rec.ApprovedAt = time.Date(2999, 1, 1, 0, 0, 0, 0, time.UTC)
		case "zero_authorized_by":
			rec.AuthorizedBy = uuid.Nil
		}
		records = append(records, rec)
	}
	if sc.Records == nil && sc.Op == "destroy" {
		for _, p := range []string{"records", "documents"} {
			records = append(records, erasure.RegisterRecord{
				ID: uuid.MustParse(ids[p]), Tenant: tenant, Purpose: keys.Purpose(p), KeyName: d.KeyNames(tenant)[keys.Purpose(p)],
				Operation: "destroy", Reason: "tenant_departure", AuthorizedBy: uuid.MustParse(authorizedBy), ApprovedAt: approved,
			})
		}
	}
	ctx := context.Background()
	var results []erasure.Destroyed
	var exists map[keys.Purpose]bool
	var callErr error
	switch sc.Op {
	case "destroy":
		results, callErr = d.Destroy(ctx, tenant, records)
	case "reapply":
		results, callErr = d.Reapply(ctx, records)
	case "exists":
		exists, callErr = d.Exists(ctx, tenant)
	default:
		return nil, fmt.Errorf("unknown op %q", sc.Op)
	}
	outResults := make([]map[string]any, 0, len(results))
	for _, r := range results {
		outResults = append(outResults, map[string]any{
			"purpose": string(r.Purpose), "confirmed": !r.ConfirmedAt.IsZero() && r.Err == nil,
			"already_absent": r.AlreadyAbsent, "found_present": r.FoundPresent, "error": class(r.Err),
		})
	}
	var existsOut any
	if exists != nil {
		m := map[string]bool{}
		for p, v := range exists {
			m[string(p)] = v
		}
		existsOut = m
	}
	return map[string]any{
		"name": sc.Name, "requests": srv.requests(), "results": outResults, "exists": existsOut, "error": class(callErr),
	}, nil
}
