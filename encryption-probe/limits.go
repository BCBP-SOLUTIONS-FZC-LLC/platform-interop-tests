package main

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"

	"github.com/google/uuid"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/envelope"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

// runLimitsCheck reports the format constants and how the PUBLIC envelope API treats the bounds of a
// Reader, SealPart and OpenPart: fixtures/encryption_limits_cases.json. The Python probe's
// limits-check must report the same lists.
func runLimitsCheck(args []string) error {
	if len(args) < 2 {
		return fmt.Errorf("limits-check requires the golden/v1 directory and the cases JSON file")
	}
	var trunc struct {
		DataKeyHex string `json:"data_key_hex"`
	}
	if err := load(args[0], "truncation.json", &trunc); err != nil {
		return fmt.Errorf("truncation.json: %w", err)
	}
	key, err := hex.DecodeString(trunc.DataKeyHex)
	if err != nil {
		return err
	}
	raw, err := os.ReadFile(args[1]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var cases struct {
		Reader []struct {
			Name   string `json:"name"`
			Size   int64  `json:"size"`
			SHA256 string `json:"sha256"`
			Limit  *int64 `json:"max_object_size"`
			Stream string `json:"stream"`
		} `json:"reader"`
		Steps []struct {
			Name  string `json:"name"`
			Steps []struct {
				Op       string `json:"op"`
				Part     uint64 `json:"part"`
				Len      int    `json:"len"`
				Fill     string `json:"fill"`
				SealedAt uint64 `json:"sealed_at"`
				Mutate   string `json:"mutate"`
			} `json:"steps"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		return err
	}
	bind, err := keys.NewBinding(uuid.MustParse("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"), keys.PurposeDocuments, "document_version", uuid.MustParse("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"))
	if err != nil {
		return err
	}
	newKey := func() (*envelope.DataKey, error) {
		return envelope.UnwrapForResume(context.Background(), fixedDecrypter{key: key}, bind, goldenWrapped)
	}

	readers := []map[string]any{}
	for _, c := range cases.Reader {
		dk, err := newKey()
		if err != nil {
			return err
		}
		var sum [32]byte
		if c.SHA256 == "nonzero" {
			sum[0] = 1
		}
		var opts []envelope.ReaderOption
		if c.Limit != nil {
			opts = append(opts, envelope.WithMaxObjectSize(*c.Limit))
		}
		var stream *bytes.Reader
		if c.Stream != "nil" {
			stream = bytes.NewReader(nil)
		}
		var r *envelope.Reader
		if stream == nil {
			r, err = envelope.NewReader(dk, nil, envelope.Expect{Size: c.Size, SHA256: sum}, opts...)
		} else {
			r, err = envelope.NewReader(dk, stream, envelope.Expect{Size: c.Size, SHA256: sum}, opts...)
		}
		if r != nil {
			_ = r.Close()
		}
		dk.Close()
		readers = append(readers, map[string]any{"name": c.Name, "result": class(err)})
	}

	steps := []map[string]any{}
	for _, c := range cases.Steps {
		dk, err := newKey()
		if err != nil {
			return err
		}
		results := []string{}
		for _, s := range c.Steps {
			switch s.Op {
			case "seal":
				_, err := envelope.SealPart(dk, s.Part, bytes.Repeat([]byte(s.Fill), s.Len))
				results = append(results, class(err))
			case "open":
				sealed, err := envelope.SealPart(dk, s.SealedAt, bytes.Repeat([]byte("d"), s.Len))
				if err != nil {
					return err
				}
				sealed = mutate(sealed, s.Mutate)
				_, err = envelope.OpenPart(dk, s.Part, sealed)
				results = append(results, class(err))
			default:
				return fmt.Errorf("unknown step op %q", s.Op)
			}
		}
		dk.Close()
		steps = append(steps, map[string]any{"name": c.Name, "results": results})
	}

	return printJSON(map[string]any{
		"language": "go",
		"check":    "limits-check",
		"protocol": "platform-encryption v1",
		"constants": map[string]any{
			"part_size": envelope.PartSize, "tag_size": envelope.TagSize, "sealed_part_size": envelope.SealedPartSize,
			"max_parts": envelope.MaxParts, "default_max_object_size": envelope.DefaultMaxObjectSize,
			"max_object_size_ceiling": envelope.MaxObjectSizeCeiling,
		},
		"reader": readers,
		"steps":  steps,
	})
}

func mutate(sealed []byte, how string) []byte {
	out := bytes.Clone(sealed)
	switch how {
	case "none":
	case "flip_first":
		out[0] ^= 0xff
	case "flip_last":
		out[len(out)-1] ^= 0xff
	case "truncate_to_15":
		out = out[:15]
	case "empty":
		out = nil
	case "drop_first_byte":
		out = out[1:]
	case "pad_to_sealed_plus_1":
		out = make([]byte, envelope.SealedPartSize+1)
	}
	return out
}
