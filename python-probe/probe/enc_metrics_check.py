from __future__ import annotations

import os
from typing import Any

from fastapicommon.metrics import MetricsOptions, init_metrics
from fastapicommon.metrics.registry import default_registry
from platform_encryption.init_metrics import init_metrics as init_encryption_metrics
from prometheus_client import CollectorRegistry

from probe.util import print_json

# The three Tier 1 metrics platform-encryption owns in the Platform Observability Registry
# (the shared platform_dependency_request_seconds and platform_library_info are read too).
_ENCRYPTION_METRICS = (
    "platform_encryption_operations_total",
    "platform_encryption_duration_seconds",
    "platform_encryption_decrypt_failures_total",
)
_DEPENDENCY_METRIC = "platform_dependency_request_seconds"


def run(args: list[str]) -> int:
    """Report the metric contract platform-encryption-py runs against: the same report as
    encryption-probe's ``enc-metrics-check`` (platform-encryption), for compare.py's
    ``encmetrics`` check.

    No OpenBao workload runs, so the labelled collectors have no series and are not gathered;
    what this proves is that fastapicommon's registry carries the same entries as
    platform-gincommon's and that the library registers its collectors without a warning.
    """
    if args:
        raise SystemExit("usage: python -m probe enc-metrics-check")
    os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "none")

    registry = CollectorRegistry()
    init_metrics(
        MetricsOptions(service_name="interop-probe", domain="iam", environment="test"),
        registry=registry,
    )
    warnings = sorted(w.metric for w in init_encryption_metrics(registry))

    reg = default_registry()
    entries: list[dict[str, Any]] = []
    for name in _ENCRYPTION_METRICS:
        m = reg.lookup(name)
        if m is None:
            raise SystemExit(f"{name} is not in the registry platform-fastapicommon carries")
        entries.append(
            {
                "name": m.name,
                "type": m.type,
                "tier": m.tier,
                "owner": m.owner,
                "status": m.status,
                "unit": m.unit,
                "buckets": m.buckets or "",
                "labels": list(m.labels),
                "label_values": {k: list(v) for k, v in m.label_values.items()},
                "help": m.help,
            }
        )
    library = reg.labels.get("library")
    dependency = reg.lookup(_DEPENDENCY_METRIC)

    families: list[dict[str, Any]] = []
    for mf in registry.collect():
        if mf.name != "platform_library_info" and not mf.name.startswith("platform_encryption_"):
            continue
        # Like Go's gatherer, list a family only once it has a series.
        if not mf.samples:
            continue
        # prometheus_client strips "_total" from a counter family's name (the exposed sample
        # keeps it); restore it so names are the literal ones a scrape and Go use.
        name = mf.name if mf.type != "counter" or mf.name.endswith("_total") else f"{mf.name}_total"
        samples = []
        for sample in mf.samples:
            samples.append(
                {
                    k: v
                    for k, v in sample.labels.items()
                    if k in ("library", "library_version", "domain", "service", "environment")
                }
            )
        families.append({"name": name, "type": mf.type, "samples": samples})
    families.sort(key=lambda f: f["name"])

    print_json(
        {
            "language": "python",
            "check": "enc-metrics-check",
            "library": "platform-encryption-py",
            "registry": entries,
            "library_values": list(library.values) if library else [],
            # The operations are named in the help text up to registry v2.12, in the governance
            # notes from v2.13 (go-probe reports the same two fields).
            "dependency_help": f"{dependency.help} {dependency.governance_notes}".strip() if dependency else "",
            "registration_warnings": warnings,
            "families": families,
        }
    )
    return 0
