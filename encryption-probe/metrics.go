package main

import (
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption/pkg/encryption"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/v2/pkg/gincommon"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/v2/pkg/obsregistry"
)

// encryptionMetrics are the three Tier 1 metrics platform-encryption owns in the Platform
// Observability Registry. platform_dependency_request_seconds and platform_library_info are
// shared entries; the check reads them too, but they are not this library's.
var encryptionMetrics = []string{
	"platform_encryption_operations_total",
	"platform_encryption_duration_seconds",
	"platform_encryption_decrypt_failures_total",
}

const dependencyMetric = "platform_dependency_request_seconds"

// runEncMetricsCheck reports the metric contract platform-encryption runs against, for
// compare.py's encmetrics check against python-probe's identical report from
// platform-encryption-py:
//
//   - "registry": the three platform_encryption_* entries of the central registry as this
//     library's gincommon carries it (type, tier, owner, status, unit, bucket preset, labels,
//     allowed label values, help), plus the `library` label's values and the
//     platform_dependency_request_seconds help (it must name the OpenBao transit operations);
//   - "registration_warnings": what encryption.InitMetrics returned (none: a warning means the
//     registry lacks an entry or its values and the library exports nothing for it);
//   - "families": the platform_* families the library exposes without an OpenBao workload
//     (platform_library_info with its sample labels).
//
// No OpenBao is needed, so the labelled collectors have no series yet and are not gathered:
// what this proves is that both languages' registries agree on the contract and that both
// libraries accept it. The series themselves are validated by each library's own scrape test
// against metricslint.
func runEncMetricsCheck(args []string) error {
	if len(args) != 0 {
		return fmt.Errorf("usage: encryption-probe enc-metrics-check")
	}
	// ObservabilityMiddlewares initialises gincommon's metrics (and tracing); keep the OTLP
	// exporter off so the probe never dials a collector.
	if err := os.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "none"); err != nil {
		return err
	}
	_ = gincommon.ObservabilityMiddlewares(gincommon.Config{
		ServiceName: "interop-probe",
		Domain:      "iam",
		Environment: "test",
	})

	warnings := []string{}
	for _, w := range encryption.InitMetrics() {
		warnings = append(warnings, w.Metric)
	}
	sort.Strings(warnings)

	reg := obsregistry.Default()
	entries := []map[string]any{}
	for _, name := range encryptionMetrics {
		m, ok := reg.Lookup(name)
		if !ok {
			return fmt.Errorf("%s is not in the registry platform-gincommon carries", name)
		}
		labelValues := map[string][]string{}
		for k, v := range m.LabelValues {
			labelValues[k] = v
		}
		entries = append(entries, map[string]any{
			"name":         m.Name,
			"type":         string(m.Type),
			"tier":         string(m.Tier),
			"owner":        m.Owner,
			"status":       string(m.Status),
			"unit":         m.Unit,
			"buckets":      m.Buckets,
			"labels":       m.Labels,
			"label_values": labelValues,
			"help":         m.Help,
		})
	}
	libraryValues := []string{}
	if l := reg.Labels["library"]; l != nil {
		libraryValues = append(libraryValues, l.Values...)
	}
	dependencyHelp := ""
	if m, ok := reg.Lookup(dependencyMetric); ok {
		// The operations are named in the help text up to gincommon v2.12, in the governance
		// notes from v2.13 (every library registering the family must share one help text).
		dependencyHelp = strings.TrimSpace(m.Help + " " + m.GovernanceNotes)
	}

	mfs, err := gincommon.MetricsGatherer().Gather()
	if err != nil {
		return fmt.Errorf("gathering metrics: %w", err)
	}
	families := []map[string]any{}
	for _, mf := range mfs {
		name := mf.GetName()
		if name != "platform_library_info" && !strings.HasPrefix(name, "platform_encryption_") {
			continue
		}
		samples := []map[string]string{}
		for _, m := range mf.GetMetric() {
			labels := map[string]string{}
			for _, lp := range m.GetLabel() {
				switch lp.GetName() {
				case "library", "library_version", "domain", "service", "environment":
					labels[lp.GetName()] = lp.GetValue()
				}
			}
			samples = append(samples, labels)
		}
		families = append(families, map[string]any{
			"name":    name,
			"type":    strings.ToLower(mf.GetType().String()),
			"samples": samples,
		})
	}
	sort.Slice(families, func(i, j int) bool { return families[i]["name"].(string) < families[j]["name"].(string) })

	return printJSON(map[string]any{
		"language":              "go",
		"check":                 "enc-metrics-check",
		"library":               "platform-encryption",
		"registry":              entries,
		"library_values":        libraryValues,
		"dependency_help":       dependencyHelp,
		"registration_warnings": warnings,
		"families":              families,
	})
}
