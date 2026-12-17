// Command encryption-probe exercises the Go side of the platform-encryption protocol v1
// compatibility contract (pair 5: platform-encryption <-> platform-encryption-py). It uses the
// library's PUBLIC API only, as an adopter would, and prints one JSON document that the Python
// probe's `encryption-check` must reproduce field for field; compare.py also checks it against
// the frozen golden fixtures (pkg/enctest/golden/v1) of the platform-encryption checkout.
//
// It is a separate module from go-probe: platform-encryption needs a newer Go toolchain and
// platform-gincommon/v2, which go-probe does not.
//
// Usage: encryption-probe encryption-check <golden/v1 directory>
//
//	encryption-probe reader-check <golden/v1 directory>
//	encryption-probe enc-metrics-check
//	encryption-probe config-check <cases.json>
//	encryption-probe keys-check <golden/v1 directory> <cases.json>
//	encryption-probe write-check <cases.json>
//	encryption-probe limits-check <golden/v1 directory> <cases.json>
//	encryption-probe wire-check <cases.json>
//	encryption-probe nesting-check <cases.json>
//
// What is covered (no OpenBao needed): sealed object parts under the fixed golden data key
// (objects.json, empty.json), the pe1 context bytes (contexts.json) and the vault:v<N>: parsing
// of tokens and wrapped keys (tokens.json). reader-check runs the truncation.json mutations through
// envelope.Reader (R1-R3). Not covered: the rebind fixtures and the hmac stored form, which need a
// transit fake on the Python side too.
package main

import (
	"fmt"
	"os"
)

func main() {
	var run func([]string) error
	if len(os.Args) >= 2 {
		switch os.Args[1] {
		case "encryption-check":
			run = runEncryptionCheck
		case "classify-check":
			run = runClassifyCheck
		case "reader-check":
			run = runReaderCheck
		case "enc-metrics-check":
			run = runEncMetricsCheck
		case "config-check":
			run = runConfigCheck
		case "keys-check":
			run = runKeysCheck
		case "limits-check":
			run = runLimitsCheck
		case "wire-check":
			run = runWireCheck
		case "nesting-check":
			run = runNestingCheck
		case "write-check":
			run = runWriteCheck
		case "write-wire-check":
			run = runWriteWireCheck
		case "env-check":
			run = runEnvCheck
		case "erasure-wire-check":
			run = runErasureWireCheck
		case "probe-check":
			run = runProbeCheck
		}
	}
	if run == nil {
		fmt.Fprintln(os.Stderr, "usage: encryption-probe <encryption-check|reader-check <golden/v1 directory>|classify-check <observed-errors.json>|config-check <cases.json>|keys-check <golden/v1 directory> <cases.json>|limits-check <golden/v1 directory> <cases.json>|wire-check <cases.json>|nesting-check <cases.json>|write-check <cases.json>|write-wire-check <cases.json>|erasure-wire-check <cases.json>|probe-check <cases.json>|env-check <cases.json>|enc-metrics-check>")
		os.Exit(2)
	}
	if err := run(os.Args[2:]); err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}
