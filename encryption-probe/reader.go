package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/envelope"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

// mutation is one entry of truncation.json's "mutation" member.
type mutation struct {
	Op    string `json:"op"`
	Part  int    `json:"part"`
	A     int    `json:"a"`
	B     int    `json:"b"`
	Bytes int    `json:"bytes"`
	Delta int    `json:"delta"`
}

// runReaderCheck seals each truncation.json vector's base object under the golden data key, applies
// the mutation to the sealed bytes, feeds them to envelope.Reader with the trusted Expect (the true
// size and SHA-256 unless the mutation overrides them) and reports the outcome: "verified" or the
// failure reason. The Python probe's reader-check must report the same list.
func runReaderCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("reader-check requires the golden/v1 directory")
	}
	var f struct {
		DataKeyHex string `json:"data_key_hex"`
		PartSize   int    `json:"part_size"`
		Vectors    []struct {
			Name              string   `json:"name"`
			BasePlaintextSize int      `json:"base_plaintext_size"`
			Mutation          mutation `json:"mutation"`
		} `json:"vectors"`
	}
	if err := load(args[0], "truncation.json", &f); err != nil {
		return fmt.Errorf("truncation.json: %w", err)
	}
	key, err := hex.DecodeString(f.DataKeyHex)
	if err != nil {
		return fmt.Errorf("data_key_hex: %w", err)
	}
	bind, err := keys.NewBinding(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), keys.PurposeDocuments, "document_version", uuid.MustParse("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"))
	if err != nil {
		return err
	}

	out := make([]map[string]any, 0, len(f.Vectors))
	for _, v := range f.Vectors {
		res, err := readMutated(key, bind, f.PartSize, v.BasePlaintextSize, v.Mutation)
		if err != nil {
			return fmt.Errorf("%s: %w", v.Name, err)
		}
		out = append(out, map[string]any{"name": v.Name, "result": res})
	}
	return printJSON(map[string]any{
		"language": "go",
		"check":    "reader-check",
		"protocol": "platform-encryption v1",
		"vectors":  out,
	})
}

func readMutated(key []byte, bind keys.Binding, partSize, size int, m mutation) (string, error) {
	pt := plaintext(size)
	dk, err := envelope.UnwrapForResume(context.Background(), fixedDecrypter{key: key}, bind, goldenWrapped)
	if err != nil {
		return "", err
	}
	defer dk.Close()

	var parts [][]byte
	for n, off := 1, 0; ; n++ {
		end := min(off+partSize, len(pt))
		sealed, err := envelope.SealPart(dk, uint64(n), pt[off:end])
		if err != nil {
			return "", err
		}
		parts = append(parts, sealed)
		off = end
		if off >= len(pt) {
			break
		}
	}

	expSize := int64(size)
	digest := sha256.Sum256(pt)
	switch m.Op {
	case "none":
	case "flip_tag":
		parts[m.Part-1][len(parts[m.Part-1])-1] ^= 0xff
	case "flip_ciphertext":
		parts[m.Part-1][0] ^= 0xff
	case "swap_parts":
		parts[m.A-1], parts[m.B-1] = parts[m.B-1], parts[m.A-1]
	case "drop_part":
		parts = append(parts[:m.Part-1:m.Part-1], parts[m.Part:]...)
	case "drop_last_part":
		parts = parts[:len(parts)-1]
	case "extra_part":
		parts = append(parts, bytes.Clone(parts[0]))
	case "trailing_byte":
		parts = append(parts, []byte{0})
	case "truncate_mid_part":
		parts[m.Part-1] = parts[m.Part-1][:len(parts[m.Part-1])/2]
	case "short_final":
		parts[len(parts)-1] = parts[len(parts)-1][:m.Bytes]
	case "wrong_size":
		expSize += int64(m.Delta)
	case "wrong_sha256":
		digest[0] ^= 0xff
	default:
		return "", fmt.Errorf("unknown mutation op %q", m.Op)
	}

	r, err := envelope.NewReader(dk, bytes.NewReader(bytes.Join(parts, nil)), envelope.Expect{Size: expSize, SHA256: digest})
	if err != nil {
		return class(err), nil
	}
	defer r.Close()
	if _, err := io.Copy(io.Discard, r); err != nil {
		return class(err), nil
	}
	if !r.Verified() {
		return "not_verified", nil
	}
	return "verified", nil
}
