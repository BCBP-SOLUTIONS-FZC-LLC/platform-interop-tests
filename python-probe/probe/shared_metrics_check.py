from __future__ import annotations

import argparse

from prometheus_client import REGISTRY

from eventcommon import metrics as events_metrics

from probe.util import print_json

SHARED_METRIC = "platform_dependency_request_seconds"


def run(args: list[str]) -> int:
    """Start fastapicommon's and eventcommon's metrics on one registry, in the order given, then
    record one call through fastapicommon's handle on the shared histogram (go-probe's
    shared-metrics-check does the same with gincommon and platform-events)."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--order", choices=("http-first", "events-first"), default="http-first")
    order = parser.parse_args(args).order

    from fastapicommon.metrics import MetricsOptions, init_metrics, new_shared_histogram

    warnings: list[str] = []

    def start_http() -> None:
        init_metrics(MetricsOptions(service_name="interop-probe", domain="iam", environment="test"))

    def start_events() -> None:
        identity = events_metrics.MetricsIdentity(domain="iam", service="interop-probe", environment="test")
        warnings.extend(str(w) for w in events_metrics.init_metrics(identity, REGISTRY))

    for start in (start_http, start_events) if order == "http-first" else (start_events, start_http):
        start()

    out: dict[str, object] = {
        "language": "python", "order": order, "warnings": warnings, "error": "", "help": "", "count": 0,
    }
    try:
        histogram = new_shared_histogram(SHARED_METRIC)
        histogram.labels(dependency="sns", operation="publish", outcome="success").observe(0.1)
    except ValueError as exc:
        out["error"] = str(exc)
    for family in REGISTRY.collect():
        if family.name == SHARED_METRIC:
            out["help"] = family.documentation
            out["count"] = int(sum(s.value for s in family.samples if s.name.endswith("_count")))
    print_json(out)
    return 0
