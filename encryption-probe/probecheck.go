package main

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encryption"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

type probeFixtureCase struct {
	Ciphertext string `json:"ciphertext"`
	Tenant     string `json:"tenant"`
	Table      string `json:"table"`
	Row        string `json:"row"`
	SHA256     string `json:"sha256"`
}

type probeScenario struct {
	Name        string                      `json:"name"`
	Mode        string                      `json:"mode"` // decrypt_only | round_trip
	Purposes    []string                    `json:"purposes"`
	ProbeTenant string                      `json:"probe_tenant"`
	Fixtures    map[string]probeFixtureCase `json:"fixtures"`
	Retries     *int                        `json:"retries"`
	Script      []wireResponse              `json:"script"`
}

// runProbeCheck runs the startup probe (DecryptOnly and RoundTrip) through the PUBLIC encryption package against a
// real local HTTP server that plays scripted answers, and reports the probe's checks (name, result, reason), the
// first failure's class and the requests that arrived. The Python probe must report the same list;
// fixtures/encryption_probe_cases.json says what each must be.
func runProbeCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("probe-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Token     string            `json:"token"`
		Templates map[string]string `json:"templates"`
		Scenarios []probeScenario   `json:"scenarios"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("probe-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte(doc.Token), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()

	out := make([]map[string]any, 0, len(doc.Scenarios))
	for _, sc := range doc.Scenarios {
		entry, err := runProbeScenario(sc, doc.Token, doc.Templates, tokenFile)
		if err != nil {
			return fmt.Errorf("%s: %w", sc.Name, err)
		}
		out = append(out, entry)
	}
	return printJSON(map[string]any{
		"language": "go", "check": "probe-check", "protocol": "platform-encryption v1", "scenarios": out,
	})
}

func runProbeScenario(sc probeScenario, token string, templates map[string]string, tokenFile string) (map[string]any, error) {
	srv := newScriptServer(sc.Script, token)
	defer srv.Close()
	tpls := map[keys.Purpose]string{}
	for _, p := range sc.Purposes {
		tpls[keys.Purpose(p)] = templates[p]
	}
	retries := 0
	if sc.Retries != nil {
		retries = *sc.Retries
		if retries == 0 {
			retries = -1
		}
	}
	c, err := transit.New(transit.Config{
		Addr: srv.URL, Mount: "transit", TokenFile: tokenFile, Environment: "local",
		Retries: retries, KeyTemplates: tpls,
	})
	if err != nil {
		return nil, err
	}
	targets := encryption.ProbeTargets{Transit: c, ProbeTenant: uuid.MustParse(sc.ProbeTenant)}
	switch sc.Mode {
	case "decrypt_only":
		targets.Mode = encryption.DecryptOnly
	case "round_trip":
		targets.Mode = encryption.RoundTrip
	default:
		return nil, fmt.Errorf("unknown mode %q", sc.Mode)
	}
	if len(sc.Fixtures) > 0 {
		targets.Fixtures = map[keys.Purpose]encryption.ProbeFixture{}
		for p, f := range sc.Fixtures {
			sum, err := hex.DecodeString(f.SHA256)
			if err != nil || len(sum) != 32 {
				return nil, fmt.Errorf("bad sha256 in %q", sc.Name)
			}
			fx := encryption.ProbeFixture{Ciphertext: f.Ciphertext}
			copy(fx.SHA256[:], sum)
			fx.Binding, err = keys.NewBinding(uuid.MustParse(f.Tenant), keys.Purpose(p), f.Table, uuid.MustParse(f.Row))
			if err != nil {
				return nil, err
			}
			targets.Fixtures[keys.Purpose(p)] = fx
		}
	}
	report, probeErr := encryption.Probe(context.Background(), targets)
	checks := make([]map[string]string, 0, len(report.Checks))
	for _, ck := range report.Checks {
		checks = append(checks, map[string]string{"name": ck.Name, "result": string(ck.Result), "reason": ck.Reason})
	}
	return map[string]any{
		"name": sc.Name, "requests": srv.requests(), "checks": checks, "first_error": class(probeErr),
	}, nil
}
