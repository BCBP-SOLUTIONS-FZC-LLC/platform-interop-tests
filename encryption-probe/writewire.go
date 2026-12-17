package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

type writeWireScenario struct {
	Name       string         `json:"name"`
	Op         string         `json:"op"` // encrypt | datakey_wrapped | hmac | latest_version | check_key
	Mount      string         `json:"mount"`
	Purpose    string         `json:"purpose"`
	Tenant     string         `json:"tenant"`
	Plaintext  string         `json:"plaintext_b64"` // encrypt and hmac input
	KeyVersion int            `json:"key_version"`   // hmac
	Retries    *int           `json:"retries"`
	Script     []wireResponse `json:"script"`
}

// runWriteWireCheck sends each write-side call (encrypt, datakey/wrapped, hmac, key read) through the PUBLIC
// transit client to a real local HTTP server that plays scripted answers, and reports the requests that
// arrived and how the call ended. The Python probe must report the same list;
// fixtures/encryption_write_wire_cases.json says what each request and result must be.
func runWriteWireCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("write-wire-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Token     string              `json:"token"`
		Row       string              `json:"row"`
		Table     string              `json:"table"`
		Templates map[string]string   `json:"templates"`
		Scenarios []writeWireScenario `json:"scenarios"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("write-wire-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte(doc.Token), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()

	out := make([]map[string]any, 0, len(doc.Scenarios))
	for _, sc := range doc.Scenarios {
		entry, err := runWriteWireScenario(sc, doc.Token, doc.Row, doc.Table, doc.Templates, tokenFile)
		if err != nil {
			return fmt.Errorf("%s: %w", sc.Name, err)
		}
		out = append(out, entry)
	}
	return printJSON(map[string]any{
		"language": "go", "check": "write-wire-check", "protocol": "platform-encryption v1", "scenarios": out,
	})
}

func runWriteWireScenario(sc writeWireScenario, token, row, table string, templates map[string]string, tokenFile string) (map[string]any, error) {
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
	c, err := transit.New(transit.Config{
		Addr: srv.URL, Mount: sc.Mount, TokenFile: tokenFile, Environment: "local",
		Retries: retries, KeyTemplates: tpls,
	})
	if err != nil {
		return nil, err
	}
	tenant := uuid.MustParse(sc.Tenant)
	pt, _ := base64.StdEncoding.DecodeString(sc.Plaintext)
	ctx := context.Background()
	var value string
	var version any
	var callErr error
	switch sc.Op {
	case "encrypt", "datakey_wrapped":
		b, err := keys.NewBinding(tenant, keys.Purpose(sc.Purpose), table, uuid.MustParse(row))
		if err != nil {
			return nil, err
		}
		if sc.Op == "encrypt" {
			var tok keys.Token
			tok, callErr = c.Encrypt(ctx, b, pt)
			value = string(tok)
		} else {
			var w keys.WrappedKey
			var v int
			w, v, callErr = c.NewWrappedKey(ctx, b)
			value = string(w)
			if callErr == nil {
				version = v
			}
		}
	case "hmac":
		value, callErr = c.HMAC(ctx, tenant, sc.KeyVersion, pt)
	case "latest_version", "check_key":
		var v int
		if sc.Op == "latest_version" {
			v, callErr = c.LatestVersion(ctx, tenant)
		} else {
			v, callErr = c.CheckKey(ctx, tenant, keys.Purpose(sc.Purpose))
		}
		if callErr == nil {
			version = v
		}
	default:
		return nil, fmt.Errorf("unknown op %q", sc.Op)
	}
	return map[string]any{
		"name": sc.Name, "requests": srv.requests(),
		"result": map[string]any{"value": value, "version": version}, "error": class(callErr),
	}, nil
}
