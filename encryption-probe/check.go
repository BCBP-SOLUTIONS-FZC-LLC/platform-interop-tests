package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encerr"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/envelope"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

// goldenWrapped is the wrapped key the fixtures carry; its value does not matter to the
// library, only that it is a vault:v<N>: token.
const goldenWrapped = "vault:v1:Z29sZGVuLWZpeHR1cmU="

// plaintext is the fixtures' rule: byte[i] = (i*131 + 7) mod 256.
func plaintext(n int) []byte {
	b := make([]byte, n)
	for i := range b {
		b[i] = byte(i*131 + 7)
	}
	return b
}

func sum(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

// fixedDecrypter answers every decrypt with one fixed key. envelope.UnwrapForResume takes the public
// keys.Decrypter port, so this is how an outside program obtains a DataKey for known key bytes
// (the library has, by design, no constructor from raw key bytes).
type fixedDecrypter struct{ key []byte }

func (d fixedDecrypter) DecryptBatch(_ context.Context, items []keys.DecryptItem) ([]keys.DecryptResult, error) {
	out := make([]keys.DecryptResult, len(items))
	for i := range items {
		out[i] = keys.DecryptResult{Plaintext: bytes.Clone(d.key)}
	}
	return out, nil
}

func load(dir, name string, v any) error {
	data, err := os.ReadFile(filepath.Join(dir, name)) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	return json.Unmarshal(data, v)
}

// class names an error's kind the way the fixtures do ("tampered", "invalid_input", ...).
func class(err error) string {
	if err == nil {
		return ""
	}
	return string(encerr.ReasonOf(err))
}

func runEncryptionCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("encryption-check requires the golden/v1 directory")
	}
	dir := args[0]

	var obj struct {
		DataKeyHex string `json:"data_key_hex"`
		PartSize   int    `json:"part_size"`
		Vectors    []struct {
			Name          string `json:"name"`
			PlaintextSize int    `json:"plaintext_size"`
		} `json:"vectors"`
	}
	if err := load(dir, "objects.json", &obj); err != nil {
		return fmt.Errorf("objects.json: %w", err)
	}
	var ctxs struct {
		Vectors []ctxCase `json:"vectors"`
		Invalid []ctxCase `json:"invalid"`
	}
	if err := load(dir, "contexts.json", &ctxs); err != nil {
		return fmt.Errorf("contexts.json: %w", err)
	}
	var toks struct {
		Valid []struct {
			Value string `json:"value"`
		} `json:"valid"`
		Malformed []struct {
			Value string `json:"value"`
		} `json:"malformed"`
	}
	if err := load(dir, "tokens.json", &toks); err != nil {
		return fmt.Errorf("tokens.json: %w", err)
	}

	key, err := hex.DecodeString(obj.DataKeyHex)
	if err != nil {
		return fmt.Errorf("data_key_hex: %w", err)
	}
	bind, err := keys.NewBinding(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), keys.PurposeDocuments, "document_version", uuid.MustParse("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"))
	if err != nil {
		return err
	}

	objects := make([]map[string]any, 0, len(obj.Vectors))
	for _, v := range obj.Vectors {
		o, err := sealObject(key, bind, obj.PartSize, v.Name, v.PlaintextSize)
		if err != nil {
			return fmt.Errorf("%s: %w", v.Name, err)
		}
		objects = append(objects, o)
	}

	contexts := make([]map[string]any, 0, len(ctxs.Vectors)+len(ctxs.Invalid))
	for _, c := range append(ctxs.Vectors, ctxs.Invalid...) {
		contexts = append(contexts, c.check())
	}

	tokens := make([]map[string]any, 0, len(toks.Valid)+len(toks.Malformed))
	add := func(v string) {
		tv, terr := keys.Token(v).Version()
		wv, werr := keys.WrappedKey(v).Version()
		tokens = append(tokens, map[string]any{
			"value":           v,
			"token_version":   tv,
			"token_error":     class(terr),
			"wrapped_version": wv,
			"wrapped_error":   class(werr),
		})
	}
	for _, v := range toks.Valid {
		add(v.Value)
	}
	for _, v := range toks.Malformed {
		add(v.Value)
	}

	return printJSON(map[string]any{
		"language": "go",
		"check":    "encryption-check",
		"protocol": "platform-encryption v1",
		"objects":  objects,
		"contexts": contexts,
		"tokens":   tokens,
	})
}

// sealObject seals the fixture plaintext part by part under the golden key (obtained through
// envelope.UnwrapForResume), opens every part again, and reports what the fixtures record.
func sealObject(key []byte, b keys.Binding, partSize int, name string, size int) (map[string]any, error) {
	dk, err := envelope.UnwrapForResume(context.Background(), fixedDecrypter{key: key}, b, goldenWrapped)
	if err != nil {
		return nil, err
	}
	defer dk.Close()

	pt := plaintext(size)
	var parts []map[string]any
	var object []byte
	var opened []byte
	for n, off := uint64(1), 0; ; n++ {
		end := min(off+partSize, len(pt))
		sealed, err := envelope.SealPart(dk, n, pt[off:end])
		if err != nil {
			return nil, err
		}
		back, err := envelope.OpenPart(dk, n, sealed)
		if err != nil {
			return nil, err
		}
		opened = append(opened, back...)
		object = append(object, sealed...)
		parts = append(parts, map[string]any{
			"number":        n,
			"sealed_len":    len(sealed),
			"sealed_sha256": sum(sealed),
			"tag_hex":       hex.EncodeToString(sealed[len(sealed)-16:]),
		})
		off = end
		if off >= len(pt) {
			break
		}
	}
	return map[string]any{
		"name":             name,
		"plaintext_size":   size,
		"plaintext_sha256": sum(pt),
		"part_count":       len(parts),
		"parts":            parts,
		"object_sha256":    sum(object),
		"opens_to_input":   bytes.Equal(opened, pt),
	}, nil
}

type ctxCase struct {
	Name    string `json:"name"`
	Tenant  string `json:"tenant"`
	Purpose string `json:"purpose"`
	Table   string `json:"table"`
	Row     string `json:"row"`
}

func (c ctxCase) check() map[string]any {
	out := map[string]any{"id": c.Tenant + "/" + c.Purpose + "/" + c.Table + "/" + c.Row, "name": c.Name, "tenant": c.Tenant, "purpose": c.Purpose, "table": c.Table, "row": c.Row}
	tenant, err1 := uuid.Parse(c.Tenant)
	row, err2 := uuid.Parse(c.Row)
	if err := errors.Join(err1, err2); err != nil {
		out["valid"], out["error"] = false, "invalid_input"
		return out
	}
	b, err := keys.NewBinding(tenant, keys.Purpose(c.Purpose), c.Table, row)
	if err != nil {
		out["valid"], out["error"] = false, class(err)
		return out
	}
	ctx, err := b.Context()
	if err != nil {
		out["valid"], out["error"] = false, class(err)
		return out
	}
	b64, err := b.ContextBase64()
	if err != nil {
		out["valid"], out["error"] = false, class(err)
		return out
	}
	out["valid"], out["error"] = true, ""
	out["context_utf8"], out["context_base64"] = string(ctx), b64
	return out
}
