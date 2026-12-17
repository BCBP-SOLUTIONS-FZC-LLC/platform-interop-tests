package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encerr"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

// runKeysCheck reports how the PUBLIC pkg/keys and the transit client treat key templates, template
// sets, key names and purpose selection: the golden purposes.json plus
// fixtures/encryption_keys_cases.json. The Python probe's keys-check must report the same lists.
func runKeysCheck(args []string) error {
	if len(args) < 2 {
		return fmt.Errorf("keys-check requires the golden/v1 directory and the cases JSON file")
	}
	var golden struct {
		Templates        map[string]string `json:"templates"`
		InvalidTemplates []struct {
			Template string `json:"template"`
		} `json:"invalid_templates"`
		Unconfigured []struct {
			Configured []string `json:"configured"`
			Purpose    string   `json:"purpose"`
		} `json:"unconfigured_purpose"`
		Vectors []struct {
			Purpose string `json:"purpose"`
			Tenant  string `json:"tenant"`
		} `json:"vectors"`
	}
	if err := load(args[0], "purposes.json", &golden); err != nil {
		return fmt.Errorf("purposes.json: %w", err)
	}
	raw, err := os.ReadFile(args[1]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var cases struct {
		Valid   []string `json:"valid_templates"`
		Invalid []string `json:"invalid_templates"`
		Sets    []struct {
			Name      string            `json:"name"`
			Templates map[string]string `json:"templates"`
		} `json:"sets"`
		KeyNames []struct {
			Template string `json:"template"`
			Tenant   string `json:"tenant"`
		} `json:"key_names"`
		Unconfigured []struct {
			Name       string   `json:"name"`
			Configured []string `json:"configured"`
			Purpose    string   `json:"purpose"`
		} `json:"unconfigured"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		return err
	}

	vectors := []map[string]any{}
	for _, v := range golden.Vectors {
		name, err := keyName(golden.Templates[v.Purpose], v.Tenant)
		vectors = append(vectors, map[string]any{"purpose": v.Purpose, "tenant": v.Tenant, "key_name": name, "result": result(err)})
	}

	templates := []map[string]any{}
	add := func(source, tpl string) {
		templates = append(templates, map[string]any{"source": source, "template": tpl, "result": result(keys.ValidateTemplate(tpl))})
	}
	for _, t := range golden.InvalidTemplates {
		add("golden", t.Template)
	}
	for _, p := range []string{"documents", "records"} { // a fixed order: the map's is random
		add("golden-valid", golden.Templates[p])
	}
	for _, t := range cases.Valid {
		add("valid", t)
	}
	for _, t := range cases.Invalid {
		add("invalid", t)
	}

	sets := []map[string]any{}
	for _, s := range cases.Sets {
		m := map[keys.Purpose]string{}
		for p, t := range s.Templates {
			m[keys.Purpose(p)] = t
		}
		sets = append(sets, map[string]any{"name": s.Name, "result": result(keys.ValidateTemplateSet(m))})
	}

	names := []map[string]any{}
	for _, k := range cases.KeyNames {
		name, err := keyName(k.Template, k.Tenant)
		names = append(names, map[string]any{"template": k.Template, "tenant": k.Tenant, "key_name": name, "result": result(err)})
	}

	unconfigured := []map[string]any{}
	for _, u := range golden.Unconfigured {
		unconfigured = append(unconfigured, unconfiguredCase("golden", u.Configured, u.Purpose, golden.Templates))
	}
	for _, u := range cases.Unconfigured {
		unconfigured = append(unconfigured, unconfiguredCase(u.Name, u.Configured, u.Purpose, golden.Templates))
	}

	return printJSON(map[string]any{
		"language":     "go",
		"check":        "keys-check",
		"protocol":     "platform-encryption v1",
		"vectors":      vectors,
		"templates":    templates,
		"sets":         sets,
		"key_names":    names,
		"unconfigured": unconfigured,
	})
}

// result is "" for success, else the reason label.
func result(err error) string { return class(err) }

// keyName fills a template for a tenant given as text. A tenant that does not parse is
// invalid_input, as the library's own callers see it.
func keyName(tpl, tenant string) (string, error) {
	u, err := uuid.Parse(tenant)
	if err != nil {
		return "", encerr.New(encerr.ReasonInvalidInput, err)
	}
	return keys.KeyName(tpl, u)
}

// unconfiguredCase runs a decrypt for `purpose` through a client configured for only `configured`
// and reports whether the call reached the (stub) OpenBao and how it ended.
func unconfiguredCase(name string, configured []string, purpose string, templates map[string]string) map[string]any {
	var hits atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":{"batch_results":[{"plaintext":"c2VjcmV0"}]}}`))
	}))
	defer srv.Close()
	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("keys-check-token-%d", os.Getpid()))
	_ = os.WriteFile(tokenFile, []byte("s.fixture"), 0o600)
	defer func() { _ = os.Remove(tokenFile) }()
	tpls := map[keys.Purpose]string{}
	for _, p := range configured {
		tpls[keys.Purpose(p)] = templates[p]
	}
	out := map[string]any{"name": name, "configured": configured, "purpose": purpose}
	c, err := transit.New(transit.Config{Addr: srv.URL, Mount: "transit", TokenFile: tokenFile, Environment: "local", Retries: -1, KeyTemplates: tpls})
	if err != nil {
		out["result"], out["reaches_openbao"] = "constructor:"+class(err), false
		return out
	}
	b, err := keys.NewBinding(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), keys.Purpose(purpose), "document_version", uuid.MustParse("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"))
	if err != nil {
		out["result"], out["reaches_openbao"] = "binding:"+class(err), false
		return out
	}
	_, err = c.DecryptBatch(context.Background(), []keys.DecryptItem{{Binding: b, Ciphertext: "vault:v1:AAAA"}})
	out["result"], out["reaches_openbao"] = class(err), hits.Load() > 0
	return out
}
