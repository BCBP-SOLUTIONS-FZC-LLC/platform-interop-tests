package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/transit"
)

type wireResponse struct {
	Status  int               `json:"status"`
	Headers map[string]string `json:"headers"`
	JSON    json.RawMessage   `json:"json"`
	Raw     string            `json:"raw"`
	PadTo   int               `json:"pad_to"` // pad the JSON answer with spaces to exactly this many bytes
}

type wireItem struct {
	Tenant  string `json:"tenant"`
	Purpose string `json:"purpose"`
	Token   string `json:"token"`
	Repeat  int    `json:"repeat"` // the item stands for this many identical ones (0 or 1: one)
}

type wireScenario struct {
	Name    string         `json:"name"`
	Mount   string         `json:"mount"`
	Purpose string         `json:"purpose"`
	Retries *int           `json:"retries"`
	Items   []wireItem     `json:"items"`
	Script  []wireResponse `json:"script"`
}

// transportHeaders are set by the HTTP stack of each language, not by the library.
var transportHeaders = map[string]bool{"host": true, "user-agent": true, "accept-encoding": true, "content-length": true, "connection": true}

// runWireCheck sends every scenario's decrypt batch through the PUBLIC transit client to a real local
// HTTP server that plays the scenario's scripted answers, and reports the requests that arrived
// (method, path, header names, JSON body) and how each item and the call ended. The Python probe's
// wire-check must report the same list; compare.py checks both against the fixture.
func runWireCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("wire-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var doc struct {
		Token     string            `json:"token"`
		Row       string            `json:"row"`
		Table     string            `json:"table"`
		Templates map[string]string `json:"templates"`
		Scenarios []wireScenario    `json:"scenarios"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	tokenFile := filepath.Join(os.TempDir(), fmt.Sprintf("wire-check-token-%d", os.Getpid()))
	if err := os.WriteFile(tokenFile, []byte(doc.Token), 0o600); err != nil {
		return err
	}
	defer func() { _ = os.Remove(tokenFile) }()

	out := make([]map[string]any, 0, len(doc.Scenarios))
	for _, sc := range doc.Scenarios {
		entry, err := runWireScenario(sc, doc.Token, doc.Row, doc.Table, doc.Templates, tokenFile)
		if err != nil {
			return fmt.Errorf("%s: %w", sc.Name, err)
		}
		out = append(out, entry)
	}
	return printJSON(map[string]any{
		"language":  "go",
		"check":     "wire-check",
		"protocol":  "platform-encryption v1",
		"scenarios": out,
	})
}

// scriptServer is a real local HTTP server that plays scripted answers in order (the last one repeats)
// and records every request that arrives. Shared by wire-check and write-wire-check.
type scriptServer struct {
	*httptest.Server
	mu   *sync.Mutex
	seen *[]map[string]any
}

func (s scriptServer) requests() []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	if *s.seen == nil {
		return []map[string]any{}
	}
	return *s.seen
}

func newScriptServer(script []wireResponse, token string) scriptServer {
	var mu sync.Mutex
	var seen []map[string]any
	n := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var parsed any
		_ = json.Unmarshal(body, &parsed)
		names := []string{}
		for k := range r.Header {
			if l := strings.ToLower(k); !transportHeaders[l] {
				names = append(names, l)
			}
		}
		sort.Strings(names)
		mu.Lock()
		seen = append(seen, map[string]any{
			"method": r.Method, "path": r.URL.Path, "headers": names,
			"token_ok": r.Header.Get("X-Vault-Token") == token, "body": parsed,
		})
		i := min(n, len(script)-1)
		n++
		mu.Unlock()
		if i < 0 {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		resp := script[i]
		for k, v := range resp.Headers {
			w.Header().Set(k, v)
		}
		if resp.Raw != "" {
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(resp.Status)
			_, _ = w.Write([]byte(resp.Raw))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(resp.Status)
		_, _ = w.Write(resp.JSON)
		if pad := resp.PadTo - len(resp.JSON); pad > 0 {
			_, _ = w.Write([]byte(strings.Repeat(" ", pad)))
		}
	}))
	return scriptServer{Server: srv, mu: &mu, seen: &seen}
}

func runWireScenario(sc wireScenario, token, row, table string, templates map[string]string, tokenFile string) (map[string]any, error) {
	srv := newScriptServer(sc.Script, token)
	defer srv.Close()

	tpls := map[keys.Purpose]string{}
	for p, t := range templates {
		tpls[keys.Purpose(p)] = t
	}
	retries := 0 // the library's default of one retry
	if sc.Retries != nil {
		retries = *sc.Retries
		if retries == 0 {
			retries = -1 // none
		}
	}
	c, err := transit.New(transit.Config{
		Addr: srv.URL, Mount: sc.Mount, TokenFile: tokenFile, Environment: "local",
		Retries: retries, KeyTemplates: tpls,
	})
	if err != nil {
		return nil, err
	}
	rowID := uuid.MustParse(row)
	items := make([]keys.DecryptItem, 0, len(sc.Items))
	for _, it := range sc.Items {
		b, err := keys.NewBinding(uuid.MustParse(it.Tenant), keys.Purpose(firstNonEmpty(it.Purpose, sc.Purpose)), table, rowID)
		if err != nil {
			return nil, err
		}
		for n := max(it.Repeat, 1); n > 0; n-- {
			items = append(items, keys.DecryptItem{Binding: b, Ciphertext: it.Token})
		}
	}
	res, err := c.DecryptBatch(context.Background(), items)
	results := []map[string]any{}
	for _, r := range res {
		pt := ""
		if r.Err == nil {
			pt = base64.StdEncoding.EncodeToString(r.Plaintext)
		}
		results = append(results, map[string]any{"plaintext": pt, "error": class(r.Err)})
	}
	return map[string]any{"name": sc.Name, "requests": srv.requests(), "results": results, "error": class(err)}, nil
}

func firstNonEmpty(a, b string) string {
	if a != "" {
		return a
	}
	return b
}
