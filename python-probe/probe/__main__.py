from __future__ import annotations

import sys


def main() -> int:
    if len(sys.argv) < 2:
        print(
            "usage: python -m probe "
            "<gucset-check|hmac-check|hmac-sign|envelope-check|metrics-check|shared-metrics-check|header-check|"
            "pg-rls-check|pg-migrate|pg-migrate-check|pg-metrics-check|enc-metrics-check|encryption-check|nesting-check|write-check|write-wire-check|erasure-wire-check|probe-check|env-check|reader-check|classify-check|config-check|keys-check|limits-check|wire-check|http-serve|problem-bodies|events-publish|"
            "events-consume|events-topology|events-send-raw|events-outbox-enqueue|events-outbox-run> [args...]",
            file=sys.stderr,
        )
        return 2

    subcommand, rest = sys.argv[1], sys.argv[2:]

    if subcommand.startswith("events-"):
        from probe.events_wire import run as run_events

        return run_events(subcommand, rest)

    if subcommand == "gucset-check":
        from probe.gucset import run
    elif subcommand == "hmac-check":
        from probe.hmac_check import run
    elif subcommand == "hmac-sign":
        from probe.hmac_check import run_sign as run
    elif subcommand == "envelope-check":
        from probe.envelope_check import run
    elif subcommand == "metrics-check":
        from probe.metrics_check import run
    elif subcommand == "shared-metrics-check":
        from probe.shared_metrics_check import run
    elif subcommand == "header-check":
        from probe.header_check import run
    elif subcommand == "problem-bodies":
        from probe.problem_bodies import run
    elif subcommand == "pg-rls-check":
        from probe.pgrls_check import run
    elif subcommand == "pg-migrate":
        from probe.migrate_check import run_migrate as run
    elif subcommand == "pg-migrate-check":
        from probe.migrate_check import run
    elif subcommand == "pg-metrics-check":
        from probe.pgmetrics_check import run
    elif subcommand == "enc-metrics-check":
        from probe.enc_metrics_check import run
    elif subcommand == "encryption-check":
        from probe.encryption import run
    elif subcommand == "reader-check":
        from probe.reader_check import run
    elif subcommand == "classify-check":
        from probe.classify_check import run
    elif subcommand == "config-check":
        from probe.config_check import run
    elif subcommand == "keys-check":
        from probe.keys_check import run
    elif subcommand == "limits-check":
        from probe.limits_check import run
    elif subcommand == "wire-check":
        from probe.wire_check import run
    elif subcommand == "write-check":
        from probe.write_check import run
    elif subcommand == "env-check":
        from probe.env_check import run
    elif subcommand == "write-wire-check":
        from probe.write_wire_check import run
    elif subcommand == "erasure-wire-check":
        from probe.erasure_wire_check import run
    elif subcommand == "probe-check":
        from probe.probe_check import run
    elif subcommand == "nesting-check":
        from probe.nesting_check import run
    elif subcommand == "http-serve":
        from probe.http_serve import run
    else:
        print(f"unknown subcommand {subcommand!r}", file=sys.stderr)
        return 2

    return run(rest)


if __name__ == "__main__":
    raise SystemExit(main())
