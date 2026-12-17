package main

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/keys"
)

// runWriteCheck reports how the public pkg/keys turns OpenBao's hmac answer into the stored lookup-hash
// form and reads a stored form's version (the pure part of the write side; fixtures/encryption_write_cases.json).
// The Python probe's write-check must report the same lists.
func runWriteCheck(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("write-check requires the cases JSON file")
	}
	raw, err := os.ReadFile(args[0]) //nolint:gosec // a fixture path given by the harness
	if err != nil {
		return err
	}
	var cases struct {
		Stored []struct {
			Name  string `json:"name"`
			Input string `json:"input"`
		} `json:"stored_hmac"`
		Version []struct {
			Name  string `json:"name"`
			Input string `json:"input"`
		} `json:"hmac_version"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		return err
	}
	stored := []map[string]any{}
	for _, c := range cases.Stored {
		out, err := keys.StoredHMAC(c.Input)
		if err != nil {
			out = result(err)
		}
		stored = append(stored, map[string]any{"name": c.Name, "stored": out})
	}
	versions := []map[string]any{}
	for _, c := range cases.Version {
		var v any
		n, err := keys.HMACVersion(c.Input)
		if err != nil {
			v = result(err)
		} else {
			v = n
		}
		versions = append(versions, map[string]any{"name": c.Name, "version": v})
	}
	return printJSON(map[string]any{
		"language": "go", "check": "write-check", "protocol": "platform-encryption v1",
		"stored_hmac": stored, "hmac_version": versions,
	})
}
