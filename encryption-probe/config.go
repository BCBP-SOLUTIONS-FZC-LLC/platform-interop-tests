package main

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/config"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

// configCase is one case of fixtures/encryption_config_cases.json.
type configCase struct {
	Name  string            `json:"name"`
	Set   map[string]string `json:"set"`
	Unset []string          `json:"unset"`
}

// runConfigCheck reads every case's environment through the library's PUBLIC pkg/config
// (FromLookup) and reports the normalised configuration, or the variable the error names. The
// Python probe's config-check must report the same list (platform_encryption.config.from_lookup).
//
// Optional values are reported as the environment holds them: null when unset. Go's own encoding
// (Retries 0 = unset, -1 = "none") is undone so that "0 retries" and "unset" stay different.
func runConfigCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("config-check requires the cases JSON file")
	}
	data, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		BaseEnv map[string]string `json:"base_env"`
		Cases   []configCase      `json:"cases"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		return err
	}

	out := make([]map[string]any, 0, len(doc.Cases))
	for _, c := range doc.Cases {
		env := map[string]string{}
		for k, v := range doc.BaseEnv {
			env[k] = v
		}
		for k, v := range c.Set {
			env[k] = v
		}
		for _, k := range c.Unset {
			delete(env, k)
		}
		cfg, err := config.FromLookup(func(name string) (string, bool) { v, ok := env[name]; return v, ok })
		entry := map[string]any{"name": c.Name}
		if err != nil {
			entry["ok"], entry["variable"], entry["reason"] = false, config.Variable(err), class(err)
			out = append(out, entry)
			continue
		}
		entry["ok"] = true
		entry["fields"] = map[string]any{
			"addr": cfg.Addr, "ca_file": cfg.CAFile, "auth_role": cfg.AuthRole, "token_file": cfg.TokenFile, "mount": cfg.Mount,
			"templates":       templates(cfg.KeyTemplates),
			"timeout_us":      nullableInt(cfg.Timeout.Microseconds()),
			"retries":         retries(cfg.Retries),
			"max_batch":       nullableInt(int64(cfg.MaxBatch)),
			"max_batch_bytes": nullableInt(int64(cfg.MaxBatchBytes)),
		}
		out = append(out, entry)
	}
	return printJSON(map[string]any{
		"language": "go",
		"check":    "config-check",
		"protocol": "platform-encryption v1",
		"cases":    out,
	})
}

func templates(m map[keys.Purpose]string) map[string]string {
	out := map[string]string{}
	for p, t := range m {
		out[string(p)] = t
	}
	return out
}

func nullableInt(n int64) any {
	if n == 0 {
		return nil
	}
	return n
}

// retries undoes pkg/config's encoding: 0 is unset, -1 is "the variable said 0".
func retries(n int) any {
	switch {
	case n == 0:
		return nil
	case n < 0:
		return 0
	}
	return n
}
