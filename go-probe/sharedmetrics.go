package main

import (
	"flag"
	"fmt"

	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-events/pkg/events"
	"github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/pkg/gincommon"
)

// The Tier 1 histogram both libraries of a language register in one process.
const sharedMetric = "platform_dependency_request_seconds"

// runSharedMetricsCheck starts gincommon's and platform-events' metrics on one registry, in the
// order given, then records one call through gincommon's handle on the shared histogram. Neither
// library may be refused: Prometheus rejects a second registration whose help, labels or
// identity differ, and the loser's metric is then missing from every scrape.
func runSharedMetricsCheck(args []string) error {
	fs := flag.NewFlagSet("shared-metrics-check", flag.ContinueOnError)
	order := fs.String("order", "http-first", "http-first or events-first")
	if err := fs.Parse(args); err != nil {
		return err
	}

	warnings := []string{}
	var vec *gincommon.HistogramVec
	var vecErr error
	startHTTP := func() {
		gincommon.ObservabilityMiddlewares(gincommon.Config{ServiceName: "interop-probe", Domain: "iam", Environment: "test"})
		vec, vecErr = gincommon.NewSharedHistogramVec(nil, sharedMetric)
	}
	startEvents := func() error {
		id := events.MetricsIdentity{Domain: "iam", Service: "interop-probe", Environment: "test"}
		ws, err := events.InitMetrics(id, gincommon.MetricsRegisterer())
		for _, w := range ws {
			warnings = append(warnings, fmt.Sprint(w))
		}
		return err
	}

	switch *order {
	case "http-first":
		startHTTP()
		if err := startEvents(); err != nil {
			return fmt.Errorf("events.InitMetrics: %w", err)
		}
	case "events-first":
		// gincommon's identity must exist before events can use its registerer.
		gincommon.ObservabilityMiddlewares(gincommon.Config{ServiceName: "interop-probe", Domain: "iam", Environment: "test"})
		if err := startEvents(); err != nil {
			return fmt.Errorf("events.InitMetrics: %w", err)
		}
		vec, vecErr = gincommon.NewSharedHistogramVec(nil, sharedMetric)
	default:
		return fmt.Errorf("unknown order %q", *order)
	}

	out := map[string]any{"language": "go", "order": *order, "warnings": warnings, "error": "", "help": "", "count": 0}
	if vecErr != nil {
		out["error"] = vecErr.Error()
		return printJSON(out)
	}
	vec.WithLabelValues("sns", "publish", "success").Observe(0.1)
	families, err := gincommon.MetricsGatherer().Gather()
	if err != nil {
		return fmt.Errorf("gathering metrics: %w", err)
	}
	for _, mf := range families {
		if mf.GetName() != sharedMetric {
			continue
		}
		out["help"] = mf.GetHelp()
		for _, m := range mf.GetMetric() {
			out["count"] = out["count"].(int) + int(m.GetHistogram().GetSampleCount())
		}
	}
	return printJSON(out)
}
