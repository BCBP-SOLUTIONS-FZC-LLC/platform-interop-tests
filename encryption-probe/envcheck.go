package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

type envCase struct {
	Name        string            `json:"name"`
	Env         map[string]string `json:"env"`         // APP_ENV / ENVIRONMENT in the process environment
	Environment *string           `json:"environment"` // Config.Environment (null: from the process environment)
	Addr        string            `json:"addr"`
	TokenFile   bool              `json:"token_file"`
	CAFile      string            `json:"ca_file"` // "" | "missing" | "empty"
	AuthRole    string            `json:"auth_role"`
	HTTPClient  bool              `json:"http_client"`
}

// runEnvCheck builds a transit client under each case's environment and reports whether the platform's
// "unknown is not local" rule accepted or refused it (no call to OpenBao is made). The Python probe's
// env-check must report the same list (fixtures/encryption_env_cases.json).
func runEnvCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("env-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Cases []envCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	dir, err := os.MkdirTemp("", "env-check-")
	if err != nil {
		return err
	}
	defer func() { _ = os.RemoveAll(dir) }()
	tokenFile := filepath.Join(dir, "token")
	emptyCA := filepath.Join(dir, "empty-ca.pem")
	for _, f := range []struct{ p, c string }{{tokenFile, "s.t"}, {emptyCA, ""}} {
		if err := os.WriteFile(f.p, []byte(f.c), 0o600); err != nil {
			return err
		}
	}
	out := []map[string]any{}
	for _, c := range doc.Cases {
		_ = os.Unsetenv("APP_ENV")
		_ = os.Unsetenv("ENVIRONMENT")
		for k, v := range c.Env {
			_ = os.Setenv(k, v)
		}
		cfg := transit.Config{
			Addr: c.Addr, Mount: "transit", AuthRole: c.AuthRole,
			KeyTemplates: map[keys.Purpose]string{keys.PurposeDocuments: "tender-document-{tenant_id}"},
		}
		if c.Environment != nil {
			cfg.Environment = *c.Environment
		}
		if c.TokenFile {
			cfg.TokenFile = tokenFile
		}
		switch c.CAFile {
		case "missing":
			cfg.CAFile = filepath.Join(dir, "no-such-ca.pem")
		case "empty":
			cfg.CAFile = emptyCA
		}
		if c.HTTPClient {
			cfg.HTTPClient = &http.Client{}
		}
		_, err := transit.New(cfg)
		out = append(out, map[string]any{"name": c.Name, "outcome": class(err)})
	}
	return printJSON(map[string]any{"language": "go", "check": "env-check", "protocol": "platform-encryption v1", "cases": out})
}
