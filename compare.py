#!/usr/bin/env python3
"""Comparison logic used by run_interop.sh — one function per check type. Each takes two (or
more) file paths of JSON probe output and exits 0 if Go and Python agree, 1 (with a diagnostic
printed to stderr) if they don't. Kept as plain Python (no dependencies) so it runs under the
system interpreter without needing python-probe's venv.
"""

from __future__ import annotations

import json
import os
import re
import sys
import zlib


def _load(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def check_gucset(go_path: str, py_path: str) -> bool:
    go = _load(go_path)
    py = _load(py_path)
    go_results = {r["name"]: (r["valid"], r["error"]) for r in go["results"]}
    py_results = {r["name"]: (r["valid"], r["error"]) for r in py["results"]}
    names = go_results.keys() | py_results.keys()
    diffs = {name: (go_results.get(name), py_results.get(name)) for name in sorted(names) if go_results.get(name) != py_results.get(name)}
    unmapped = py.get("unmapped_identity_errors", [])
    if diffs or unmapped or not go["all_match"] or not py["all_match"]:
        misses = {lang: [r["name"] for r in doc["results"] if not r["matches_fixture"]] for lang, doc in (("go", go), ("py", py))}
        print(f"gucset mismatch: go_all_match={go['all_match']} py_all_match={py['all_match']} "
              f"(go,py) diffs={diffs} fixture misses={misses} "
              f"pgcommon.IDENTITY_ERRORS without a fixture code={unmapped}", file=sys.stderr)
        return False
    return True


def check_rls(go_path: str, py_path: str) -> bool:
    go = _load(go_path)
    py = _load(py_path)
    if sorted(go["visible_ids"]) != sorted(py["visible_ids"]):
        print(f"rls mismatch: go={go['visible_ids']} py={py['visible_ids']}", file=sys.stderr)
        return False
    return True


def check_envelope(go_path: str, py_path: str) -> bool:
    go = _load(go_path)["parsed"]
    py = _load(py_path)["parsed"]
    diffs = {k: (go[k], py.get(k)) for k in go if go[k] != py.get(k)}
    if diffs:
        print(f"envelope mismatch: {diffs}", file=sys.stderr)
        return False
    return True


def check_metrics(go_path: str, py_path: str) -> bool:
    """Tier 1 (platform_*) parity: Go's set must equal Python's plus the Go
    metrics the Python port declares it does not emit (GO_ONLY_METRICS)."""
    go_doc, py_doc = _load(go_path), _load(py_path)
    go = set(go_doc["metric_names"])
    py = set(py_doc["metric_names"])
    go_only = set(py_doc.get("go_only", []))
    if not py_doc.get("tier1_supported", True):
        print("metrics mismatch: this eventcommon has no Tier 1 metrics (pre-standard); "
              "it needs the Enterprise Platform Observability Standard port", file=sys.stderr)
        return False
    problems = []
    if go_only & py:
        problems.append(f"declared go_only but emitted by Python: {sorted(go_only & py)}")
    if go_only - go:
        problems.append(f"declared go_only but not in Go's registry: {sorted(go_only - go)}")
    if py - go:
        problems.append(f"py_only={sorted(py - go)}")
    if go - py - go_only:
        problems.append(f"go_only (undeclared)={sorted(go - py - go_only)}")
    # What a scrape of a freshly initialised registry exposes: both clients gather a
    # family only once it has a series, so the pre-created series must be the same.
    if "gathered_with_samples" in go_doc and "gathered_with_samples" in py_doc:
        go_g, py_g = set(go_doc["gathered_with_samples"]), set(py_doc["gathered_with_samples"])
        if go_g != py_g:
            problems.append(f"gathered families differ: go_only={sorted(go_g - py_g)} py_only={sorted(py_g - go_g)}")
    if problems:
        print("metrics mismatch: " + "; ".join(problems), file=sys.stderr)
        return False
    return True


# What every pg-migrate-check roundtrip step must report (python-probe/probe/migrate_check.py
# ROUNDTRIP_STEPS runs them in order on one database). Runner steps: the listed keys of the
# probe result ("error_has" = substring of "error"). CLI steps: pgcommon-migrate status's exit
# code and stdout.
_DIV0 = "division by zero"
MIGRATE_ROUNDTRIP_EXPECTED: dict[str, dict] = {
    "go_steps_2": {"ok": True, "outcome": "changed"},
    "py_version_after_go_steps_2": {"ok": True, "version": 2, "dirty": False},
    "py_cli_status_after_go_steps_2": {"exit_code": 0, "stdout": "version: 2 dirty: false"},
    "py_steps_1": {"ok": True, "outcome": "changed"},
    "go_version_after_py_steps_1": {"ok": True, "version": 3, "dirty": False},
    "py_down_1": {"ok": True, "outcome": "changed"},
    "go_version_after_py_down_1": {"ok": True, "version": 2, "dirty": False},
    "go_up_fails_at_4": {"ok": False, "error_code": "error", "error_has": _DIV0},
    "go_version_dirty_4": {"ok": True, "version": 4, "dirty": True},
    "py_version_dirty_4_from_go": {"ok": True, "version": 4, "dirty": True},
    "py_cli_status_dirty_4_from_go": {"exit_code": 3, "stdout": "version: 4 dirty: true"},
    "py_up_refuses_dirty_from_go": {"ok": False, "error_code": "dirty"},
    "py_force_3": {"ok": True},
    "go_version_after_py_force_3": {"ok": True, "version": 3, "dirty": False},
    "py_up_fails_at_4": {"ok": False, "error_code": "error", "error_has": _DIV0},
    "py_version_dirty_4": {"ok": True, "version": 4, "dirty": True},
    "go_version_dirty_4_from_py": {"ok": True, "version": 4, "dirty": True},
    "go_up_refuses_dirty_from_py": {"ok": False, "error_code": "dirty"},
    "go_force_3": {"ok": True},
    "py_version_after_go_force_3": {"ok": True, "version": 3, "dirty": False},
    "go_down_3": {"ok": True, "outcome": "changed"},
    "py_version_none_after_go_down_3": {"ok": True, "version": None, "dirty": False},
    "py_cli_status_none_after_go_down_3": {"exit_code": 0, "stdout": "version: none (no migrations applied)"},
    "py_up_from_none_fails_at_4": {"ok": False, "error_code": "error", "error_has": _DIV0},
    "go_version_dirty_4_after_py_up": {"ok": True, "version": 4, "dirty": True},
}

# A DECLARED Go/Python divergence, not a bug (pgcommon-py ARCHITECTURE.md § Divergences from
# Go, "Migration advisory lock"): Go's Runner steps golang-migrate one migration at a time, and
# golang-migrate takes and releases the advisory lock per step, so a runner waiting on the lock
# takes over between two of Go's migrations; pgcommon-py holds the lock for its whole run. Both
# keep every migration exactly-once (each reads the version under the lock). Observable effect
# when Go leads and Python waits from inside Go's slow migration 2: Go applies 1-2, Python 3.
# If Go ever holds the lock for the whole run, this check fails and says so: delete this then.
GO_LOCKS_PER_MIGRATION = {"go_leader_applies": [1, 2], "python_follower_applies": [3]}

_ADVISORY_LOCK_SALT = 1486364155  # golang-migrate database.GenerateAdvisoryLockId


def _golang_migrate_lock_key(database_name: str, schema: str, table: str) -> int:
    return (zlib.crc32("\x00".join([schema, table, database_name]).encode()) * _ADVISORY_LOCK_SALT) & 0xFFFFFFFF


def _short(result: dict) -> dict:
    return {k: result.get(k) for k in ("ok", "error_code", "version", "dirty", "outcome", "error", "exit_code", "stdout") if k in result}


def _migrate_roundtrip(rt: dict, problems: list[str]) -> None:
    """(a) each runner reads, refuses and recovers what the other wrote."""
    steps = {s["step"]: s for s in rt["steps"]}
    for name in MIGRATE_ROUNDTRIP_EXPECTED.keys() - steps.keys():
        problems.append(f"roundtrip step {name} missing from the report")
    for name, step in steps.items():
        want = MIGRATE_ROUNDTRIP_EXPECTED.get(name)
        if want is None:
            problems.append(f"roundtrip step {name} has no expectation in compare.py")
            continue
        got = step["result"]
        bad = {}
        for k, v in want.items():
            if k == "error_has":
                if v not in (got.get("error") or ""):
                    bad[k] = (v, got.get("error"))
            elif got.get(k, "<absent>") != v:
                bad[k] = (v, got.get(k, "<absent>"))
        if bad:
            problems.append(f"roundtrip {name} ({step['runner']} {step['action']}): want/got {bad}; result={_short(got)}")
    if rt.get("failed_migration_left_objects"):
        problems.append("roundtrip: the failed migration 4 left interop_never_created behind (not rolled back)")


def _migrate_lock_keys(lk: dict, problems: list[str]) -> None:
    """(b) the key each runner holds, observed in pg_locks, is the same — and is
    golang-migrate's key for the expected (databaseName, schema, table)."""
    for v in lk["variants"]:
        name = v["variant"]
        inputs = v["lock_inputs"]
        expected = _golang_migrate_lock_key(inputs["database_name"], inputs["schema"], inputs["table"])
        for lang in ("go", "python"):
            r = v[lang]["result"]
            if not r.get("ok") or r.get("outcome") != "changed":
                problems.append(f"lock_keys {name}: {lang} run did not apply the migrations: {_short(r)}")
            if len(v[lang]["held_keys"]) != 1:
                problems.append(f"lock_keys {name}: {lang} held {v[lang]['held_keys']} (want exactly one advisory key)")
        if v["go"]["held_keys"] != v["python"]["held_keys"]:
            problems.append(f"lock_keys {name}: Go locked {v['go']['held_keys']}, Python locked {v['python']['held_keys']} — "
                            "a Go and a Python runner would migrate this table concurrently")
        elif v["go"]["held_keys"] != [expected]:
            problems.append(f"lock_keys {name}: both locked {v['go']['held_keys']}, golang-migrate's key for {inputs} is {expected}")


def _migrate_serialisation(rounds: list, problems: list[str]) -> None:
    """(c) started together, they serialise on the lock; every migration applied once."""
    for rnd in rounds:
        tag = f"serialisation {rnd['leader']}-first"
        lead, follow = rnd["leader_result"], rnd["follower_result"]
        if not rnd["leader_was_in_slow_migration_when_follower_started"]:
            problems.append(f"{tag}: the leader was never seen holding the lock inside the slow migration")
        if not lead.get("ok") or not follow.get("ok"):
            problems.append(f"{tag}: a runner failed: leader={_short(lead)} follower={_short(follow)}")
        if len(rnd["leader_held_keys"]) != 1 or rnd["follower_waited_keys"] != rnd["leader_held_keys"]:
            problems.append(f"{tag}: follower waited on {rnd['follower_waited_keys']}, leader held {rnd['leader_held_keys']} "
                            "(want: the follower blocked on the leader's one key)")
        if "Lock:advisory" not in rnd["lock_wait_events"]:
            problems.append(f"{tag}: no session was seen waiting on an advisory lock ({rnd['lock_wait_events']})")
        applied: dict[int, list[str]] = {}
        for e in rnd["effects"]:
            applied.setdefault(e["version"], []).extend([e["applied_by"]] * e["count"])
        if sorted(applied) != [1, 2, 3] or any(len(by) != 1 for by in applied.values()):
            problems.append(f"{tag}: migrations not applied exactly once each: {applied}")
        if rnd["final_version"] != {"version": 3, "dirty": False}:
            problems.append(f"{tag}: final tracking row {rnd['final_version']}, want version 3 clean")
        by = {v: who[0] for v, who in applied.items() if len(who) == 1}
        leader_app, follower_app = f"interop-{rnd['leader']}", f"interop-{rnd['follower']}"
        if rnd["leader"] == "python":
            if follow.get("outcome") != "no_change" or any(w != leader_app for w in by.values()):
                problems.append(f"{tag}: the Go follower should wait out the whole Python run and report no change; "
                                f"follower={_short(follow)} applied_by={by}")
        else:
            want_by = {v: leader_app for v in GO_LOCKS_PER_MIGRATION["go_leader_applies"]}
            want_by |= {v: follower_app for v in GO_LOCKS_PER_MIGRATION["python_follower_applies"]}
            if by != want_by or follow.get("outcome") != "changed":
                if follow.get("outcome") == "no_change" and all(w == leader_app for w in by.values()):
                    problems.append(f"{tag}: Go now holds the lock for its whole run — the declared divergence "
                                    "GO_LOCKS_PER_MIGRATION no longer holds; delete it and expect no_change here")
                else:
                    problems.append(f"{tag}: want applied_by={want_by} and a 'changed' Python follower "
                                    f"(GO_LOCKS_PER_MIGRATION); got applied_by={by} follower={_short(follow)}")


_MIGRATE_SCENARIOS = {
    "roundtrip": _migrate_roundtrip,
    "lock_keys": _migrate_lock_keys,
    "serialisation": _migrate_serialisation,
}


def check_migrate(report_path: str, scenario: str = "all") -> bool:
    """pg-migrate-check: the Go and Python migration runners are interchangeable on one
    database. `scenario` limits the check to one section of the report."""
    report = _load(report_path)
    problems: list[str] = []
    for name, check in _MIGRATE_SCENARIOS.items():
        if scenario in ("all", name):
            check(report[name], problems)
    if scenario != "all" and scenario not in _MIGRATE_SCENARIOS:
        problems.append(f"unknown scenario {scenario!r} (want one of {sorted(_MIGRATE_SCENARIOS)})")
    if problems:
        print(f"pg-migrate mismatch ({scenario}):\n  " + "\n  ".join(problems), file=sys.stderr)
        return False
    return True


def _parse_skip(key: str) -> tuple[str, str, str] | None:
    """'metric{label="value"}' -> (metric, label, value); None for any other shape."""
    m = re.fullmatch(r'(\w+)\{(\w+)="([^"]*)"\}', key)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def check_pgmetrics(go_path: str, py_path: str) -> bool:
    """Tier 1 platform_db_* parity: the registry entries and the live registered families.

    Every field must be equal, except the Go label values the Python port declares it cannot
    emit (pgcommon.metrics_registry.SKIPPED_IN_PYTHON, reported as "skipped_in_python"); a
    declaration this check can observe must hold (Go emits the value, Python does not)."""
    go, py = _load(go_path), _load(py_path)
    problems: list[str] = []
    for lang, doc in (("go", go), ("python", py)):
        if doc["registration_warnings"]:
            problems.append(f"{lang}: registration warnings for {doc['registration_warnings']}")
        reg_names = {e["name"] for e in doc["registry"]}
        fam_names = {f["name"] for f in doc["families"]}
        if reg_names != fam_names:
            problems.append(f"{lang}: registry and registered families differ: registry-only={sorted(reg_names - fam_names)} "
                            f"registered-only={sorted(fam_names - reg_names)}")

    go_reg = {e["name"]: e for e in go["registry"]}
    py_reg = {e["name"]: e for e in py["registry"]}
    go_fam = {f["name"]: f for f in go["families"]}
    py_fam = {f["name"]: f for f in py["families"]}
    if go_reg.keys() != py_reg.keys():
        problems.append(f"registry names differ: go-only={sorted(go_reg.keys() - py_reg.keys())} "
                        f"py-only={sorted(py_reg.keys() - go_reg.keys())}")
    if go_fam.keys() != py_fam.keys():
        problems.append(f"registered families differ: go-only={sorted(go_fam.keys() - py_fam.keys())} "
                        f"py-only={sorted(py_fam.keys() - go_fam.keys())}")

    reg_fields = ("type", "tier", "status", "help", "required_labels", "approved_labels", "label_values", "label_rule_labels")
    for name in sorted(go_reg.keys() & py_reg.keys()):
        g, p = go_reg[name], py_reg[name]
        for f in reg_fields:
            if g[f] != p[f]:
                problems.append(f"registry {name}.{f}: go={g[f]!r} py={p[f]!r}")
        # Go's RegistryEntry has no buckets; Python's must equal what Go registers.
        if name in go_fam and p.get("buckets", []) != go_fam[name]["buckets"]:
            problems.append(f"registry {name}.buckets: py registry={p.get('buckets')} go registered={go_fam[name]['buckets']}")

    skips: dict[tuple[str, str], set[str]] = {}
    for key in py.get("skipped_in_python", []):
        parsed = _parse_skip(key)
        if parsed:
            skips.setdefault(parsed[:2], set()).add(parsed[2])

    for name in sorted(go_fam.keys() & py_fam.keys()):
        g, p = go_fam[name], py_fam[name]
        for f in ("type", "help", "labels", "buckets"):
            if g[f] != p[f]:
                problems.append(f"family {name}.{f}: go={g[f]!r} py={p[f]!r}")
        if not set(go_reg.get(name, {}).get("required_labels", [])) <= set(g.get("const_labels", [])):
            problems.append(f"family {name}: Go const labels {g.get('const_labels')} do not cover the identity labels")
        go_vals, py_vals = g["observed_label_values"], p["observed_label_values"]
        for label in sorted(go_vals.keys() | py_vals.keys()):
            gv, pv = set(go_vals.get(label, [])), set(py_vals.get(label, []))
            declared = skips.get((name, label), set())
            for value in sorted(declared):
                if value not in gv or value in pv:
                    problems.append(f"family {name}: SKIPPED_IN_PYTHON declares {label}=\"{value}\" Go-only, "
                                    f"but go emits={sorted(gv)} py emits={sorted(pv)}")
            if gv - declared != pv:
                problems.append(f"family {name}: {label} values go={sorted(gv)} py={sorted(pv)} "
                                f"(declared Go-only: {sorted(declared)})")

    if problems:
        print("pg-metrics mismatch:\n  " + "\n  ".join(problems), file=sys.stderr)
        return False
    return True


def check_whoami(go_path: str, py_path: str) -> bool:
    go = _load(go_path)
    py = _load(py_path)
    fields = ("tenant_id", "user_id", "roles")
    diffs = {f: (go.get(f), py.get(f)) for f in fields if go.get(f) != py.get(f)}
    if diffs:
        print(f"whoami mismatch: {diffs}", file=sys.stderr)
        return False
    return True


# RFC 9457 Problem Details (gincommon v2 / fastapicommon): the members every problem carries,
# and the ones that must be identical for the same error regardless of the serving language.
_PROBLEM_REQUIRED = {"type", "title", "status", "instance", "traceId", "errorCode", "timestamp"}
_PROBLEM_SAME = ("type", "title", "status", "detail", "errorCode")
_PROBLEM_MEDIA_TYPE = "application/problem+json"


def check_error_shape(
    go_path: str,
    py_path: str,
    go_status: str,
    py_status: str,
    go_content_type: str = _PROBLEM_MEDIA_TYPE,
    py_content_type: str = _PROBLEM_MEDIA_TYPE,
) -> bool:
    """Both languages' 401 for a request without identity is the same RFC 9457 problem:
    application/problem+json, all required members, identical type/title/status/detail/
    errorCode, and no tenantId (the identity was not verified). instance, traceId and
    timestamp are per-request and may differ."""
    go = _load(go_path)
    py = _load(py_path)
    ok = True
    if go_status != "401" or py_status != "401":
        print(f"error_shape: expected both 401, got go={go_status} py={py_status}", file=sys.stderr)
        ok = False
    for lang, ct in (("go", go_content_type), ("py", py_content_type)):
        if ct.split(";", 1)[0].strip().lower() != _PROBLEM_MEDIA_TYPE:
            print(f"error_shape: {lang} Content-Type {ct!r}, want {_PROBLEM_MEDIA_TYPE}", file=sys.stderr)
            ok = False
    for lang, body in (("go", go), ("py", py)):
        missing = _PROBLEM_REQUIRED - set(body)
        if missing:
            print(f"error_shape: {lang} problem is missing {sorted(missing)}: {body}", file=sys.stderr)
            ok = False
        if "tenantId" in body:
            print(f"error_shape: {lang} 401 carries tenantId {body['tenantId']!r}", file=sys.stderr)
            ok = False
    for k in _PROBLEM_SAME:
        if go.get(k) != py.get(k):
            print(f"error_shape: {k} differs: go={go.get(k)!r} py={py.get(k)!r}", file=sys.stderr)
            ok = False
    return ok


# The extension members both probes' /problem-extensions send, as they must appear on the wire:
# after the standard members, sorted by name (upper case first), the colliding and invalid
# names (status, traceId, TenantID, bad-name) dropped.
_PROBLEM_EXTENSIONS_TAIL = ',"Zeta":true,"active_workflows":["wf-1","wf-2"],"record_version":7}'
_PROBLEM_TIMESTAMP = re.compile(r'"timestamp":"[^"]*"')


_FIELD_CODES_FRAGMENT = (
    '"validationErrors":[{"field":"flows[0]","message":"is invalid","code":"DUPLICATE_SEQUENCE_FLOW"},'
    '{"field":"name","message":"is required"}]'
)


def check_problem_field_codes(
    go_path: str,
    py_path: str,
    go_status: str,
    py_status: str,
    go_content_type: str,
    py_content_type: str,
    request_id: str,
) -> bool:
    """Both languages send the same 400 validation-failed problem whose field errors carry an
    optional `code` (gincommon / fastapicommon field-error codes): byte for byte except the
    per-request timestamp, `code` after `field` and `message` and absent when unset."""
    with open(go_path, encoding="utf-8") as f:
        go_raw = f.read()
    with open(py_path, encoding="utf-8") as f:
        py_raw = f.read()
    ok = True
    if go_status != "400" or py_status != "400":
        print(f"problem_field_codes: expected both 400, got go={go_status} py={py_status}", file=sys.stderr)
        ok = False
    for lang, ct in (("go", go_content_type), ("py", py_content_type)):
        if ct.split(";", 1)[0].strip().lower() != _PROBLEM_MEDIA_TYPE:
            print(f"problem_field_codes: {lang} Content-Type {ct!r}, want {_PROBLEM_MEDIA_TYPE}", file=sys.stderr)
            ok = False
    for lang, raw in (("go", go_raw), ("py", py_raw)):
        try:
            body = json.loads(raw)
        except ValueError:
            print(f"problem_field_codes: {lang} body is not JSON: {raw!r}", file=sys.stderr)
            return False
        if _FIELD_CODES_FRAGMENT not in raw or raw.count('"code"') != 1 or body.get("traceId") != request_id:
            print(f"problem_field_codes: {lang} field errors differ from {_FIELD_CODES_FRAGMENT}: {raw}", file=sys.stderr)
            ok = False
    go_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', go_raw)
    py_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', py_raw)
    if go_norm != py_norm:
        print(f"problem_field_codes: bodies differ (timestamp masked):\n  go={go_norm}\n  py={py_norm}", file=sys.stderr)
        ok = False
    return ok


def check_problem_extensions(
    go_path: str,
    py_path: str,
    go_status: str,
    py_status: str,
    go_content_type: str,
    py_content_type: str,
    request_id: str,
) -> bool:
    """Both languages send the same 409 problem with RFC 9457 extension members (gincommon
    v2.1.0 / fastapicommon 0.4.0), byte for byte except the per-request timestamp: same
    standard members in the same order, traceId from the shared x-request-id, the verified
    tenantId, then the extension members sorted by name with every standard-member or
    invalid name dropped."""
    with open(go_path, encoding="utf-8") as f:
        go_raw = f.read()
    with open(py_path, encoding="utf-8") as f:
        py_raw = f.read()
    ok = True
    if go_status != "409" or py_status != "409":
        print(f"problem_extensions: expected both 409, got go={go_status} py={py_status}", file=sys.stderr)
        ok = False
    for lang, ct in (("go", go_content_type), ("py", py_content_type)):
        if ct.split(";", 1)[0].strip().lower() != _PROBLEM_MEDIA_TYPE:
            print(f"problem_extensions: {lang} Content-Type {ct!r}, want {_PROBLEM_MEDIA_TYPE}", file=sys.stderr)
            ok = False
    for lang, raw in (("go", go_raw), ("py", py_raw)):
        if not raw.endswith(_PROBLEM_EXTENSIONS_TAIL):
            print(f"problem_extensions: {lang} body does not end with {_PROBLEM_EXTENSIONS_TAIL}: {raw}", file=sys.stderr)
            ok = False
        try:
            body = json.loads(raw)
        except ValueError:
            print(f"problem_extensions: {lang} body is not JSON: {raw!r}", file=sys.stderr)
            return False
        if body.get("status") != 409 or body.get("traceId") != request_id or raw.count('"status"') != 1:
            print(f"problem_extensions: {lang} standard members overwritten: {raw}", file=sys.stderr)
            ok = False
    go_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', go_raw)
    py_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', py_raw)
    if go_norm != py_norm:
        print(f"problem_extensions: bodies differ (timestamp masked):\n  go={go_norm}\n  py={py_norm}", file=sys.stderr)
        ok = False
    return ok


def check_problem_same(
    label: str,
    go_path: str,
    py_path: str,
    go_status: str,
    py_status: str,
    go_content_type: str,
    py_content_type: str,
    status: str,
    member: str,
    expected: str,
) -> bool:
    """Both languages send the same problem, byte for byte except the per-request timestamp,
    with the given status, and `member` (detail, instance or validationErrors) equal to the
    JSON value `expected`, so the two agreeing on the wrong answer still fails."""
    with open(go_path, encoding="utf-8") as f:
        go_raw = f.read()
    with open(py_path, encoding="utf-8") as f:
        py_raw = f.read()
    ok = True
    want = json.loads(expected)
    if go_status != status or py_status != status:
        print(f"{label}: expected both {status}, got go={go_status} py={py_status}", file=sys.stderr)
        ok = False
    for lang, ct in (("go", go_content_type), ("py", py_content_type)):
        if ct.split(";", 1)[0].strip().lower() != _PROBLEM_MEDIA_TYPE:
            print(f"{label}: {lang} Content-Type {ct!r}, want {_PROBLEM_MEDIA_TYPE}", file=sys.stderr)
            ok = False
    for lang, raw in (("go", go_raw), ("py", py_raw)):
        try:
            body = json.loads(raw)
        except ValueError:
            print(f"{label}: {lang} body is not JSON: {raw!r}", file=sys.stderr)
            return False
        if body.get(member) != want:
            print(f"{label}: {lang} {member} = {body.get(member)!r}, want {want!r}", file=sys.stderr)
            ok = False
    go_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', go_raw)
    py_norm = _PROBLEM_TIMESTAMP.sub('"timestamp":"-"', py_raw)
    if go_norm != py_norm:
        print(f"{label}: bodies differ (timestamp masked):\n  go={go_norm}\n  py={py_norm}", file=sys.stderr)
        ok = False
    return ok


def check_shared_metrics(*paths: str) -> bool:
    """In every run (each language, each start order) neither library was refused, the call
    landed on the one shared histogram, and all four registered the same help text."""
    runs = [_load(p) for p in paths]
    ok = True
    for run in runs:
        where = f"shared_metrics: {run['language']} {run['order']}"
        if run["warnings"] or run["error"] or run["count"] != 1:
            print(f"{where}: warnings={run['warnings']} error={run['error']!r} count={run['count']}", file=sys.stderr)
            ok = False
    helps = {run["help"] for run in runs}
    if len(helps) != 1 or "" in helps:
        print(f"shared_metrics: help texts differ or are missing: {sorted(helps)}", file=sys.stderr)
        ok = False
    return ok


def check_trace_continuity(go_path: str, py_path: str) -> bool:
    go = _load(go_path)
    py = _load(py_path)
    ok = True
    if go.get("own_trace_id") != go.get("peer_response", {}).get("trace_id"):
        print(f"go->python trace mismatch: {go.get('own_trace_id')} != {go.get('peer_response', {}).get('trace_id')}", file=sys.stderr)
        ok = False
    if py.get("own_trace_id") != py.get("peer_response", {}).get("trace_id"):
        print(f"python->go trace mismatch: {py.get('own_trace_id')} != {py.get('peer_response', {}).get('trace_id')}", file=sys.stderr)
        ok = False
    return ok


_ENVELOPE_FIELDS = ("id", "type", "source", "specversion", "tenant_id", "trace_id",
                    "correlation_id", "subject", "actor", "ip_address", "user_agent", "time")


def check_events_wire(sent_path: str, got_path: str, options: str = "") -> bool:
    """One SNS/SQS direction: every event the producer probe sent was handled once by the
    consumer probe, with the same envelope fields and payload, routing attributes,
    handler context (trace ID, tenant GUC, baggage), a span link to the producer's trace
    and — per `options` (comma-separated: codec, hmac, fifo) — a decoded codec payload, a
    verifying HMAC signature, and FIFO per-group order."""
    flags = set(filter(None, options.split(",")))
    sent_doc, got_doc = _load(sent_path), _load(got_path)
    sent, got = sent_doc["sent"], got_doc["received"]
    producer = sent_doc["language"]
    problems: list[str] = []
    if len(got) != len(sent):
        problems.append(f"received {len(got)} of {len(sent)}")
    by_id = {g["envelope"]["id"]: g for g in got}
    for s in sent:
        env, key = s["envelope"], s["key"]
        g = by_id.get(env["id"])
        if g is None:
            problems.append(f"{key}: not received")
            continue
        r = g["envelope"]
        for field in _ENVELOPE_FIELDS:
            if env.get(field, "") != r.get(field, ""):
                problems.append(f"{key}: {field} sent {env.get(field)!r}, handler saw {r.get(field)!r}")
        if "codec" in flags:
            if not r.get("dataschema"):
                problems.append(f"{key}: dataschema missing after codec decode")
        elif env.get("dataschema", "") != r.get("dataschema", ""):
            problems.append(f"{key}: dataschema differs")
        if r.get("data") != env.get("data"):
            problems.append(f"{key}: data differs")
        if json.loads(g["payload_raw"] or "null") != env.get("data"):
            problems.append(f"{key}: handler payload differs: {g['payload_raw'][:120]}")
        if g["trace_id_ctx"] != env.get("trace_id", ""):
            problems.append(f"{key}: handler trace ID {g['trace_id_ctx']!r}")
        if not g["has_tenant_guc"] or g["tenant_guc"] != env.get("tenant_id", ""):
            problems.append(f"{key}: handler tenant GUC {g['tenant_guc']!r}")
        want_baggage = {"probe.lang": "go" if producer == "go" else "py"}
        if g.get("baggage") != want_baggage:
            problems.append(f"{key}: handler baggage {g.get('baggage')!r}, want {want_baggage!r}")
        attrs = g.get("attributes") or {}
        want = {"EventType": env["type"], "Source": env["source"], "EventID": env["id"]}
        if env.get("tenant_id"):
            want["TenantID"] = env["tenant_id"]
        if env.get("subject"):
            want["Subject"] = env["subject"]
        for k, v in want.items():
            if attrs.get(k) != v:
                problems.append(f"{key}: attribute {k}={attrs.get(k)!r}, want {v!r}")
        if "traceparent" not in attrs:
            problems.append(f"{key}: no traceparent attribute")
        if s["producer_trace_id"] not in (g.get("linked_trace_ids") or []):
            problems.append(f"{key}: consumer span not linked to the producer's trace")
        if "hmac" in flags and g.get("hmac_ok") is not True:
            problems.append(f"{key}: the producer's HMAC signature does not verify")
    if "fifo" in flags:
        group_of = {s["envelope"]["id"]: s["group"] for s in sent}
        order = [g["envelope"]["id"] for g in got]
        for grp in sorted(set(group_of.values())):
            want_order = [s["envelope"]["id"] for s in sent if s["group"] == grp]
            got_order = [i for i in order if group_of.get(i) == grp]
            if got_order != want_order:
                problems.append(f"FIFO group {grp}: handled out of order")
    for p in problems:
        print(f"events-wire ({producer}->{got_doc['language']}): {p}", file=sys.stderr)
    return not problems


def check_events_raw(go_path: str, py_path: str) -> bool:
    """Hand-crafted SQS bodies (events_raw_bodies.json): both consumers make the same
    decision — handle, or drop as malformed — and hand the handler the same envelope."""
    go = {g["attributes"]["Case"]: g for g in _load(go_path)["received"]}
    py = {g["attributes"]["Case"]: g for g in _load(py_path)["received"]}
    problems = []
    # A consumer that handled nothing at all while the other handled cases is a receive problem
    # (the emulator delivered nothing within the consumer's window), not ten per-case decisions:
    # the probe cannot tell "dropped" from "never received", so say so once and clearly.
    for lang, mine, other in (("Go", go, py), ("Python", py, go)):
        if other and not mine:
            problems.append(f"the {lang} consumer handled none of the {len(other)} bodies the other handled: "
                            "most likely it received no messages within its window (emulator timing), not a "
                            "per-case disagreement; re-run, and treat a repeat as a real consumer defect")
    for case in sorted(set(go) | set(py)):
        g, p = go.get(case), py.get(case)
        if (g is None) != (p is None):
            problems.append(f"{case}: Go {'handled' if g else 'dropped'}, Python {'handled' if p else 'dropped'}")
            continue
        for k in sorted(set(g["envelope"]) | set(p["envelope"])):
            if g["envelope"].get(k) != p["envelope"].get(k):
                problems.append(f"{case}: {k} Go={g['envelope'].get(k)!r} Python={p['envelope'].get(k)!r}")
        if json.loads(g["payload_raw"] or "null") != json.loads(p["payload_raw"] or "null"):
            problems.append(f"{case}: handler payload differs")
        for k in ("trace_id_ctx", "tenant_guc"):
            if g[k] != p[k]:
                problems.append(f"{case}: {k} Go={g[k]!r} Python={p[k]!r}")
    for p in problems:
        print(f"events-raw: {p}", file=sys.stderr)
    return not problems


def check_events_outbox(enqueued_path: str, got_path: str) -> bool:
    """Shared outbox: every event one language enqueued was published by the other
    language's runner and handled by the consumer, ordered-key events in enqueue order."""
    enq, got = _load(enqueued_path), _load(got_path)["received"]
    seen = [g["envelope"]["id"] for g in got]
    problems = []
    if sorted(seen) != sorted(enq["ids"]):
        problems.append(f"handled {len(seen)} of {len(enq['ids'])} enqueued events")
    if [i for i in seen if i in enq["ordered_ids"]] != enq["ordered_ids"]:
        problems.append("ordered-key events handled out of enqueue order")
    if any(g["tenant_guc"] != "acme" for g in got):
        problems.append("handler tenant GUC is not the enqueued tenant")
    for p in problems:
        print(f"events-outbox: {p}", file=sys.stderr)
    return not problems


def check_encryption(go_path: str, golden_dir: str, py_path: str = "") -> bool:
    """Pair 5 (platform-encryption <-> platform-encryption-py), protocol v1.

    Each probe's output must match the frozen golden fixtures of the platform-encryption
    checkout (pkg/enctest/golden/v1): sealed parts under the fixed data key, the pe1 context
    bytes, and vault:v<N>: parsing. When py_path is given the two probes must also agree with
    each other field for field. Without it only the Go side is proven against the fixtures.
    """
    import os

    def fixture(name: str) -> dict:
        return _load(os.path.join(golden_dir, name))

    problems: list[str] = []

    def against_fixtures(doc: dict, lang: str) -> None:
        objs = {o["name"]: o for o in doc["objects"]}
        for v in fixture("objects.json")["vectors"]:
            o = objs.get(v["name"])
            if o is None:
                problems.append(f"{lang}: object {v['name']} missing")
                continue
            if not o["opens_to_input"]:
                problems.append(f"{lang}: object {v['name']} does not open to its plaintext")
            for key in ("object_sha256", "part_count", "plaintext_sha256", "plaintext_size"):
                if o[key] != v[key]:
                    problems.append(f"{lang}: object {v['name']} {key} {o[key]!r} != fixture {v[key]!r}")
            got = {p["number"]: p for p in o["parts"]}
            for want in v["parts"]:
                part = got.get(want["number"], {})
                for key in ("sealed_len", "sealed_sha256", "tag_hex"):
                    if key in want and part.get(key) != want[key]:
                        problems.append(f"{lang}: object {v['name']} part {want['number']} {key} differs from the fixture")
        ctx_doc = fixture("contexts.json")
        ctxs = {c["id"]: c for c in doc["contexts"]}
        for v in ctx_doc["vectors"]:
            c = ctxs.get("/".join((v["tenant"], v["purpose"], v["table"], v["row"])), {})
            if not c.get("valid") or c.get("context_base64") != v["context_base64"] or c.get("context_utf8") != v["context_utf8"]:
                problems.append(f"{lang}: context {v['context_utf8']} differs from the fixture")
        for v in ctx_doc["invalid"]:
            c = ctxs.get("/".join((v["tenant"], v["purpose"], v["table"], v["row"])), {})
            if c.get("valid") or c.get("error") != v["result"]:
                problems.append(f"{lang}: invalid context {v['name']!r} answered {c.get('error')!r}, fixture {v['result']!r}")
        toks = {t["value"]: t for t in doc["tokens"]}
        tok_doc = fixture("tokens.json")
        for v in tok_doc["valid"]:
            t = toks.get(v["value"], {})
            if t.get("token_version") != v["version"] or t.get("wrapped_version") != v["version"] or t.get("token_error") or t.get("wrapped_error"):
                problems.append(f"{lang}: token {v['value']!r} did not parse as version {v['version']}")
        for v in tok_doc["malformed"]:
            t = toks.get(v["value"], {})
            if t.get("token_error") != v["stored_class"] or t.get("wrapped_error") != v["stored_class"]:
                problems.append(f"{lang}: malformed {v['value']!r} classified {t.get('token_error')!r}/{t.get('wrapped_error')!r}, fixture {v['stored_class']!r}")

    go = _load(go_path)
    against_fixtures(go, "go")
    if py_path:
        py = _load(py_path)
        against_fixtures(py, "py")
        strip = lambda d: {k: v for k, v in d.items() if k != "language"}
        if strip(go) != strip(py):
            problems.append("go and py outputs differ")
    for p in problems:
        print(f"encryption: {p}", file=sys.stderr)
    return not problems


# The operations of platform-encryption's OpenBao transit client; the shared
# platform_dependency_request_seconds help must name them (the entry has no label_values).
ENCRYPTION_DEPENDENCY_OPERATIONS = ("login", "encrypt", "decrypt", "datakey", "hmac", "keys", "config", "delete")
ENCRYPTION_METRICS = (
    "platform_encryption_operations_total",
    "platform_encryption_duration_seconds",
    "platform_encryption_decrypt_failures_total",
)


def check_encmetrics(go_path: str, py_path: str | None = None) -> bool:
    """Pair 5: the platform_encryption_* metric contract in both languages.

    Each side reports the three entries of the central registry as its own gincommon carries
    it, whether the library's InitMetrics accepted them, and the families it exposes without an
    OpenBao workload (platform_library_info). They must be equal: the registries carry the same
    entries (a fastapicommon that was not re-vendored fails here), every entry is `approved`,
    neither library gets a registration warning, and each reports its own library value.

    Without `py_path` (platform-encryption-py not checked out) only the Go side's own contract
    is checked; the cross-language comparison is skipped."""
    go = _load(go_path)
    py = _load(py_path) if py_path else None
    problems: list[str] = []
    sides = [("go", go, "platform-encryption")]
    if py is not None:
        sides.append(("python", py, "platform-encryption-py"))
    for lang, doc, library in sides:
        if doc["registration_warnings"]:
            problems.append(f"{lang}: registration warnings for {doc['registration_warnings']}")
        names = [e["name"] for e in doc["registry"]]
        if names != list(ENCRYPTION_METRICS):
            problems.append(f"{lang}: registry entries {names}, want {list(ENCRYPTION_METRICS)}")
        for e in doc["registry"]:
            if e["status"] != "approved" or e["tier"] != "platform" or e["owner"] != "platform-encryption":
                problems.append(f"{lang}: {e['name']} is status={e['status']} tier={e['tier']} owner={e['owner']}, "
                                "want approved/platform/platform-encryption")
        for value in ("platform-encryption", "platform-encryption-py"):
            if value not in doc["library_values"]:
                problems.append(f"{lang}: library value {value!r} is not in the registry's `library` vocabulary")
        for op in ENCRYPTION_DEPENDENCY_OPERATIONS:
            if op not in doc["dependency_help"]:
                problems.append(f"{lang}: platform_dependency_request_seconds help and governance notes do not name the OpenBao operation {op!r}")
        info = [f for f in doc["families"] if f["name"] == "platform_library_info"]
        got = sorted(s.get("library", "") for f in info for s in f["samples"])
        if got != [library]:
            problems.append(f"{lang}: platform_library_info library values {got}, want {[library]}")
        if doc["library"] != library:
            problems.append(f"{lang}: reports library {doc['library']!r}, want {library!r}")

    if py is None:
        if problems:
            print("enc-metrics mismatch:\n  " + "\n  ".join(problems), file=sys.stderr)
            return False
        return True

    # The registries must agree entry for entry (the central registry is vendored byte for byte).
    for g, p in zip(go["registry"], py["registry"]):
        for f in ("name", "type", "tier", "owner", "status", "unit", "buckets", "labels", "label_values", "help"):
            if g.get(f) != p.get(f):
                problems.append(f"registry {g['name']}.{f}: go={g.get(f)!r} py={p.get(f)!r}")
    if go["library_values"] != py["library_values"]:
        problems.append(f"library_values differ: go={go['library_values']!r} py={py['library_values']!r}")
    if go["dependency_help"] != py["dependency_help"]:
        problems.append("platform_dependency_request_seconds help or governance notes differ between the registries (re-vendor fastapicommon)")
    strip = lambda fams: [{k: v for k, v in x.items() if k != "samples"} for x in fams]
    if strip(go["families"]) != strip(py["families"]):
        problems.append(f"exposed families differ: go={strip(go['families'])} py={strip(py['families'])}")
    if problems:
        print("enc-metrics mismatch:\n  " + "\n  ".join(problems), file=sys.stderr)
        return False
    return True


def check_reader(go_path: str, golden_dir: str, py_path: str = "") -> bool:
    """Pair 5: the truncation.json mutations through each library's verifying Reader (R1-R3).

    Every vector must end in the fixture's result ("verified" or "tampered"); when py_path is given
    the two languages must also agree vector by vector.
    """
    import os

    fx = _load(os.path.join(golden_dir, "truncation.json"))
    want = {v["name"]: v["result"] for v in fx["vectors"]}
    problems: list[str] = []
    runs = {"go": _load(go_path)}
    if py_path:
        runs["python"] = _load(py_path)
    for lang, doc in runs.items():
        got = {v["name"]: v["result"] for v in doc["vectors"]}
        for name, exp in want.items():
            if name not in got:
                problems.append(f"{lang}: vector {name!r} missing")
            elif got[name] != exp:
                problems.append(f"{lang}: {name!r}: got {got[name]!r}, fixture says {exp!r}")
        for name in got.keys() - want.keys():
            problems.append(f"{lang}: unexpected vector {name!r}")
    for p in problems:
        print(f"  reader-check: {p}")
    return not problems


def check_classify(go_path: str, py_path: str = "") -> bool:
    """Pair 5: how each library classifies every recorded OpenBao decrypt answer.

    The two probes replay the same answers (platform-encryption's observed-errors testdata)
    through their public transit client; each entry must get the same reason and retry flag in both
    languages. Independently of the other language, the damaged-ciphertext answers of LLD-GAP 49
    must be `tampered` (never protocol_error) and nothing may be retryable except
    engine_unavailable and timeout. Without py_path only those Go-side rules are checked.
    """
    problems: list[str] = []
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    gap49 = {"item-bad-b64-ciphertext", "item-no-prefix", "item-version-unknown", "item-short-ciphertext"}
    for lang, doc in docs.items():
        if not doc["entries"]:
            problems.append(f"{lang}: no entries replayed")
        by_name = {e["name"]: e for e in doc["entries"]}
        for n in sorted(gap49):
            e = by_name.get(n)
            if e is None:
                problems.append(f"{lang}: {n!r} was not replayed")
            elif e["reason"] != "tampered":
                problems.append(f"{lang}: {n!r}: got {e['reason']!r}, want 'tampered' (LLD-GAP 49)")
        for e in doc["entries"]:
            want_retry = e["reason"] in ("engine_unavailable", "timeout")
            if e["retryable"] != want_retry:
                problems.append(f"{lang}: {e['name']!r}: retryable={e['retryable']} for reason {e['reason']!r}")
    if py_path:
        g = {e["name"]: e for e in docs["go"]["entries"]}
        p = {e["name"]: e for e in docs["python"]["entries"]}
        for n in sorted(g.keys() | p.keys()):
            if n not in g or n not in p:
                problems.append(f"{n!r} replayed by only one language (go={n in g}, python={n in p})")
            elif (g[n]["reason"], g[n]["retryable"]) != (p[n]["reason"], p[n]["retryable"]):
                problems.append(
                    f"{n!r}: go says {g[n]['reason']!r} (retryable={g[n]['retryable']}), "
                    f"python says {p[n]['reason']!r} (retryable={p[n]['retryable']})"
                )
    for m in problems:
        print(f"  classify-check: {m}")
    return not problems


def check_config(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the environment configuration (LLD section 12), read by both libraries.

    Every case of fixtures/encryption_config_cases.json is read through platform-encryption's
    pkg/config and platform-encryption-py's config module. Each language must produce what the
    fixture says (the configuration, or a ConfigError naming the fixture's variable and never a
    value), so a library cannot drift while the other follows; and the two must agree case for case.
    The fixture is hand-authored, not generated from either library.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    expected = {c["name"]: c["expect"] for c in fixture["cases"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {c["name"]: c for c in doc["cases"]}
        for name in sorted(expected.keys() - got.keys()):
            problems.append(f"{lang}: case {name!r} was not run")
        for name in sorted(got.keys() - expected.keys()):
            problems.append(f"{lang}: case {name!r} is not in the fixture")
        for name, want in expected.items():
            c = got.get(name)
            if c is None:
                continue
            if c["ok"] != want["ok"]:
                problems.append(f"{lang}: {name!r}: ok={c['ok']}, fixture says ok={want['ok']}")
            elif want["ok"]:
                fields = {**fixture["base_fields"], **want["fields"]}
                if c["fields"] != fields:
                    diff = sorted(k for k in fields.keys() | c["fields"].keys() if fields.get(k) != c["fields"].get(k))
                    problems.append(f"{lang}: {name!r}: fields differ from the fixture in {diff}")
            else:
                if c["variable"] != want["variable"]:
                    problems.append(f"{lang}: {name!r}: names {c['variable']!r}, fixture says {want['variable']!r}")
                if c["reason"] != "config_invalid":
                    problems.append(f"{lang}: {name!r}: reason {c['reason']!r}, want 'config_invalid'")
    if py_path:
        g = {c["name"]: c for c in docs["go"]["cases"]}
        p = {c["name"]: c for c in docs["python"]["cases"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                problems.append(f"{name!r}: go says {g[name]}, python says {p[name]}")
    if not fixture["cases"]:
        problems.append("the fixture has no cases")
    for m in problems:
        print(f"  config-check: {m}")
    return not problems


def check_keys(go_path: str, golden_dir: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: key templates, template sets, key names and purpose selection (LLD 4.4, 5.7, PE-D-8).

    Both libraries are run over the golden purposes.json and fixtures/encryption_keys_cases.json
    (hand-authored from the LLD rule: {tenant_id} exactly once, everything else [a-z0-9_-]; two
    purposes must name different keys; a key name is the template filled with the canonical
    lower-case UUID; a purpose that is not configured is refused before any request). Each language
    must give the fixture's answer, and the two must agree entry for entry.
    """
    problems: list[str] = []
    golden = _load(os.path.join(golden_dir, "purposes.json"))
    cases = _load(cases_path)
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    want_templates = (
        [("golden", t["template"], "config_invalid") for t in golden["invalid_templates"]]
        + [("golden-valid", golden["templates"][p], "") for p in ("documents", "records")]
        + [("valid", t, "") for t in cases["valid_templates"]]
        + [("invalid", t, "config_invalid") for t in cases["invalid_templates"]]
    )
    for lang, doc in docs.items():
        got = [(t["source"], t["template"], t["result"]) for t in doc["templates"]]
        if got != want_templates:
            bad = [(g, w) for g, w in zip(got, want_templates, strict=False) if g != w]
            problems.append(f"{lang}: templates: {len(bad)} differ from the fixture, first {bad[:1]} (of {len(got)}/{len(want_templates)})")
        if len(doc["vectors"]) != len(golden["vectors"]):
            problems.append(f"{lang}: vectors: {len(doc['vectors'])} reported, golden has {len(golden['vectors'])}")
        for v, w in zip(doc["vectors"], golden["vectors"], strict=False):
            if (v["purpose"], v["tenant"], v["key_name"], v["result"]) != (w["purpose"], w["tenant"], w["key_name"], ""):
                problems.append(f"{lang}: golden key name for {w['purpose']}/{w['tenant']}: got {v['key_name']!r} ({v['result']!r}), want {w['key_name']!r}")
        if [s["name"] for s in doc["sets"]] != [s["name"] for s in cases["sets"]]:
            problems.append(f"{lang}: sets: not the fixture's cases")
        for s, w in zip(doc["sets"], cases["sets"], strict=False):
            want = "" if w["result"] == "ok" else w["result"]
            if s["result"] != want:
                problems.append(f"{lang}: set {w['name']!r}: got {s['result']!r}, want {want!r}")
        if len(doc["key_names"]) != len(cases["key_names"]):
            problems.append(f"{lang}: key_names: {len(doc['key_names'])} reported, fixture has {len(cases['key_names'])}")
        for k, w in zip(doc["key_names"], cases["key_names"], strict=False):
            if (k["template"], k["tenant"]) != (w["template"], w["tenant"]):
                problems.append(f"{lang}: key_names out of order at {w['template']!r}/{w['tenant']!r}")
            elif w["result"] in ("config_invalid", "invalid_input"):
                if (k["result"], k["key_name"]) != (w["result"], ""):
                    problems.append(f"{lang}: key name for {w['template']!r}/{w['tenant_name']}: got {k['result']!r} {k['key_name']!r}, want {w['result']!r}")
            elif (k["result"], k["key_name"]) != ("", w["result"]):
                problems.append(f"{lang}: key name for {w['template']!r}/{w['tenant_name']}: got {k['key_name']!r}, want {w['result']!r}")
        want_unconf = [("golden", u["configured"], u["purpose"], u["result"], u["reaches_openbao"]) for u in golden["unconfigured_purpose"]] + [
            (u["name"], u["configured"], u["purpose"], u["result"], u["reaches_openbao"]) for u in cases["unconfigured"]
        ]
        got_unconf = [(u["name"], u["configured"], u["purpose"], u["result"], u["reaches_openbao"]) for u in doc["unconfigured"]]
        if got_unconf != want_unconf:
            problems.append(f"{lang}: unconfigured purpose: got {got_unconf}, want {want_unconf}")
    if py_path:
        for part in ("vectors", "templates", "sets", "key_names", "unconfigured"):
            g, p = docs["go"][part], docs["python"][part]
            if g != p:
                first = next((i for i, (a, b) in enumerate(zip(g, p, strict=False)) if a != b), min(len(g), len(p)))
                problems.append(f"{part}: go and python differ at entry {first}: go {g[first:first + 1]}, python {p[first:first + 1]}")
    for m in problems:
        print(f"  keys-check: {m}")
    return not problems


def check_limits(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: format limits (LLD 5.4, PE-OQ-14) in platform-encryption and platform-encryption-py.

    The constants (8 MiB parts, 16-byte tags, 2^20 parts, a 64 GiB default object limit, an 8 TiB
    ceiling), the Reader's construction rules and max_object_size option, and the bounds of
    SealPart/OpenPart including W3. The fixture is hand-authored from the LLD; each language must
    give its answers and the two must agree.
    """
    problems: list[str] = []
    cases = _load(cases_path)
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        if doc["constants"] != cases["constants"]:
            diff = sorted(k for k in cases["constants"] if doc["constants"].get(k) != cases["constants"][k])
            problems.append(f"{lang}: constants differ from the fixture in {diff}")
        if [r["name"] for r in doc["reader"]] != [r["name"] for r in cases["reader"]]:
            problems.append(f"{lang}: reader cases are not the fixture's")
        for r, w in zip(doc["reader"], cases["reader"], strict=False):
            if r["result"] != w["result"]:
                problems.append(f"{lang}: reader {w['name']!r}: got {r['result']!r}, want {w['result']!r}")
        if [s["name"] for s in doc["steps"]] != [s["name"] for s in cases["steps"]]:
            problems.append(f"{lang}: step cases are not the fixture's")
        for s, w in zip(doc["steps"], cases["steps"], strict=False):
            want = [x["result"] for x in w["steps"]]
            if s["results"] != want:
                at = next(i for i, (a, b) in enumerate(zip(s["results"], want, strict=False)) if a != b)
                problems.append(f"{lang}: {w['name']!r}: step {at} ({w['steps'][at]}): got {s['results'][at]!r}, want {want[at]!r}")
    if py_path:
        for part in ("constants", "reader", "steps"):
            if docs["go"][part] != docs["python"][part]:
                problems.append(f"{part}: go and python differ")
    for m in problems:
        print(f"  limits-check: {m}")
    return not problems


def check_wire(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: decrypt requests as they go over the wire, from each library's transit client.

    Both clients run every scenario of fixtures/encryption_wire_cases.json against a real local HTTP
    server that plays scripted answers. The fixture (hand-authored; the pe1 contexts come from the
    specification's formula) says which requests must arrive (method, path, JSON body, in order and
    count) and how each item and the call must end. Each language must match it; only X-Vault-Token,
    Content-Type and Accept may be sent, with the configured token; and the two outputs must be
    identical. A redirect must not be followed and a static token must not be re-sent after a 403.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    allowed, required = set(fixture["allowed_headers"]), set(fixture["required_headers"])
    want = {sc["name"]: sc["expect"] for sc in fixture["scenarios"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {sc["name"]: sc for sc in doc["scenarios"]}
        for name in sorted(want.keys() - got.keys()):
            problems.append(f"{lang}: scenario {name!r} was not run")
        for name, exp in want.items():
            sc = got.get(name)
            if sc is None:
                continue
            seen = [{k: r[k] for k in ("method", "path", "body")} for r in sc["requests"]]
            if seen != exp["requests"]:
                problems.append(f"{lang}: {name!r}: {len(seen)} request(s) arrived, fixture expects {len(exp['requests'])}"
                                + ("" if len(seen) != len(exp["requests"]) else "; a method, path or body differs"))
            if sc["results"] != exp["results"]:
                problems.append(f"{lang}: {name!r}: results {sc['results']}, fixture says {exp['results']}")
            if sc["error"] != exp["error"]:
                problems.append(f"{lang}: {name!r}: the call ended {sc['error']!r}, fixture says {exp['error']!r}")
            for r in sc["requests"]:
                names = set(r["headers"])
                if not names <= allowed:
                    problems.append(f"{lang}: {name!r}: headers beyond the allow-list: {sorted(names - allowed)}")
                if not required <= names:
                    problems.append(f"{lang}: {name!r}: a required header is missing: {sorted(required - names)}")
                if not r["token_ok"]:
                    problems.append(f"{lang}: {name!r}: X-Vault-Token was not the configured token")
    if py_path:
        g = {sc["name"]: sc for sc in docs["go"]["scenarios"]}
        p = {sc["name"]: sc for sc in docs["python"]["scenarios"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                diff = sorted(k for k in g[name] if g[name][k] != p[name].get(k))
                problems.append(f"{name!r}: go and python differ in {diff}")
    if not fixture["scenarios"]:
        problems.append("the fixture has no scenarios")
    for m in problems:
        print(f"  wire-check: {m}")
    return not problems


def check_write_wire(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the write side's requests as they go over the wire (encrypt, datakey/wrapped, hmac, key read).

    Same method as check_wire: both public transit clients run every scenario of
    fixtures/encryption_write_wire_cases.json against a real local HTTP server that plays scripted
    answers. The hand-authored fixture says which requests must arrive (method, path, JSON body, in order
    and count) and how the call must end; each language must match it, send only allowed headers with the
    configured token, and the two outputs must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    allowed, required = set(fixture["allowed_headers"]), set(fixture["required_headers"])
    want = {sc["name"]: sc["expect"] for sc in fixture["scenarios"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {sc["name"]: sc for sc in doc["scenarios"]}
        for name in sorted(want.keys() - got.keys()):
            problems.append(f"{lang}: scenario {name!r} was not run")
        for name, exp in want.items():
            sc = got.get(name)
            if sc is None:
                continue
            seen = [{k: r[k] for k in ("method", "path", "body")} for r in sc["requests"]]
            if seen != exp["requests"]:
                problems.append(f"{lang}: {name!r}: requests {seen}, fixture expects {exp['requests']}")
            if sc["result"] != exp["result"]:
                problems.append(f"{lang}: {name!r}: result {sc['result']}, fixture says {exp['result']}")
            if sc["error"] != exp["error"]:
                problems.append(f"{lang}: {name!r}: the call ended {sc['error']!r}, fixture says {exp['error']!r}")
            for r in sc["requests"]:
                names = set(r["headers"])
                if not names <= allowed:
                    problems.append(f"{lang}: {name!r}: headers beyond the allow-list: {sorted(names - allowed)}")
                if not required <= names:
                    problems.append(f"{lang}: {name!r}: a required header is missing: {sorted(required - names)}")
                if not r["token_ok"]:
                    problems.append(f"{lang}: {name!r}: X-Vault-Token was not the configured token")
    if py_path:
        g = {sc["name"]: sc for sc in docs["go"]["scenarios"]}
        p = {sc["name"]: sc for sc in docs["python"]["scenarios"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                diff = sorted(k for k in g[name] if g[name][k] != p[name].get(k))
                problems.append(f"{name!r}: go and python differ in {diff}")
    if not fixture["scenarios"]:
        problems.append("the fixture has no scenarios")
    for m in problems:
        print(f"  write-wire-check: {m}")
    return not problems


def check_erasure_wire(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the erasure Destroyer's requests as they go over the wire (key read, deletion_allowed config, delete).

    Same method as check_wire: both public transit clients run every scenario of
    fixtures/encryption_erasure_wire_cases.json against a real local HTTP server that plays scripted
    answers. The hand-authored fixture says which requests must arrive (method, path, JSON body, in order
    and count) and how the call must end; each language must match it, send only allowed headers with the
    configured token, and the two outputs must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    allowed, required = set(fixture["allowed_headers"]), set(fixture["required_headers"])
    want = {sc["name"]: sc["expect"] for sc in fixture["scenarios"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {sc["name"]: sc for sc in doc["scenarios"]}
        for name in sorted(want.keys() - got.keys()):
            problems.append(f"{lang}: scenario {name!r} was not run")
        for name, exp in want.items():
            sc = got.get(name)
            if sc is None:
                continue
            seen = [{k: r[k] for k in ("method", "path", "body")} for r in sc["requests"]]
            if seen != exp["requests"]:
                problems.append(f"{lang}: {name!r}: requests {seen}, fixture expects {exp['requests']}")
            if sc["results"] != exp["results"]:
                problems.append(f"{lang}: {name!r}: results {sc['results']}, fixture says {exp['results']}")
            if sc["exists"] != exp["exists"]:
                problems.append(f"{lang}: {name!r}: exists {sc['exists']}, fixture says {exp['exists']}")
            if sc["error"] != exp["error"]:
                problems.append(f"{lang}: {name!r}: the call ended {sc['error']!r}, fixture says {exp['error']!r}")
            for r in sc["requests"]:
                names = set(r["headers"])
                if not names <= allowed:
                    problems.append(f"{lang}: {name!r}: headers beyond the allow-list: {sorted(names - allowed)}")
                if not required <= names:
                    problems.append(f"{lang}: {name!r}: a required header is missing: {sorted(required - names)}")
                if not r["token_ok"]:
                    problems.append(f"{lang}: {name!r}: X-Vault-Token was not the configured token")
    if py_path:
        g = {sc["name"]: sc for sc in docs["go"]["scenarios"]}
        p = {sc["name"]: sc for sc in docs["python"]["scenarios"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                diff = sorted(k for k in g[name] if g[name][k] != p[name].get(k))
                problems.append(f"{name!r}: go and python differ in {diff}")
    if not fixture["scenarios"]:
        problems.append("the fixture has no scenarios")
    for m in problems:
        print(f"  erasure-wire-check: {m}")
    return not problems


def check_probe(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the startup probe's reports (check names, results, reasons) and the requests it sends.

    Same method as check_wire: both public transit clients run every scenario of
    fixtures/encryption_erasure_wire_cases.json against a real local HTTP server that plays scripted
    answers. The hand-authored fixture says which requests must arrive (method, path, JSON body, in order
    and count) and how the call must end; each language must match it, send only allowed headers with the
    configured token, and the two outputs must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    allowed, required = set(fixture["allowed_headers"]), set(fixture["required_headers"])
    want = {sc["name"]: sc["expect"] for sc in fixture["scenarios"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {sc["name"]: sc for sc in doc["scenarios"]}
        for name in sorted(want.keys() - got.keys()):
            problems.append(f"{lang}: scenario {name!r} was not run")
        for name, exp in want.items():
            sc = got.get(name)
            if sc is None:
                continue
            seen = [{k: r[k] for k in ("method", "path", "body")} for r in sc["requests"]]
            if seen != exp["requests"]:
                problems.append(f"{lang}: {name!r}: requests {seen}, fixture expects {exp['requests']}")
            if sc["checks"] != exp["checks"]:
                problems.append(f"{lang}: {name!r}: checks {sc['checks']}, fixture says {exp['checks']}")
            if sc["first_error"] != exp["first_error"]:
                problems.append(f"{lang}: {name!r}: first error {sc['first_error']!r}, fixture says {exp['first_error']!r}")
            for r in sc["requests"]:
                names = set(r["headers"])
                if not names <= allowed:
                    problems.append(f"{lang}: {name!r}: headers beyond the allow-list: {sorted(names - allowed)}")
                if not required <= names:
                    problems.append(f"{lang}: {name!r}: a required header is missing: {sorted(required - names)}")
                if not r["token_ok"]:
                    problems.append(f"{lang}: {name!r}: X-Vault-Token was not the configured token")
    if py_path:
        g = {sc["name"]: sc for sc in docs["go"]["scenarios"]}
        p = {sc["name"]: sc for sc in docs["python"]["scenarios"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                diff = sorted(k for k in g[name] if g[name][k] != p[name].get(k))
                problems.append(f"{name!r}: go and python differ in {diff}")
    if not fixture["scenarios"]:
        problems.append("the fixture has no scenarios")
    for m in problems:
        print(f"  probe-check: {m}")
    return not problems


def check_env(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the 'unknown is not local' rule (LLD 5.7, 12), as each transit client applies it.

    Each case builds a client under an environment (explicit name, APP_ENV, ENVIRONMENT) and a set of
    settings; the hand-authored fixture says whether it must be accepted or refused as `config_invalid`. Each
    language must match it and the two reports must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    want = {c["name"]: c["expect"] for c in fixture["cases"]}
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        got = {c["name"]: c["outcome"] for c in doc["cases"]}
        for name, exp in want.items():
            if name not in got:
                problems.append(f"{lang}: case {name!r} was not run")
            elif got[name] != exp:
                problems.append(f"{lang}: {name!r}: outcome {got[name]!r}, fixture says {exp!r}")
    if py_path:
        g = {c["name"]: c["outcome"] for c in docs["go"]["cases"]}
        p = {c["name"]: c["outcome"] for c in docs["python"]["cases"]}
        for name in sorted(g.keys() & p.keys()):
            if g[name] != p[name]:
                problems.append(f"{name!r}: go says {g[name]!r}, python {p[name]!r}")
    if not fixture["cases"]:
        problems.append("the fixture has no cases")
    for m in problems:
        print(f"  env-check: {m}")
    return not problems


def check_nesting(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: one public call is one operation (platform-encryption LLD-GAP 27).

    Each library runs a real unwrap (which decrypts the wrapped key through decrypt_batch) and then a
    real decrypt_batch, and reports the operations and durations series its metrics hold. The
    fixture says the unwrap is counted once, its inner decrypt_batch not at all, and the direct
    decrypt_batch once. Each language must match it and the two reports must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    want = fixture["expect"]
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    for lang, doc in docs.items():
        if doc["operations"] != want["operations"]:
            problems.append(f"{lang}: operations {doc['operations']}, fixture says {want['operations']}")
        if doc["durations"] != want["durations"]:
            problems.append(f"{lang}: durations {doc['durations']}, fixture says {want['durations']}")
    for m in problems:
        print(f"  nesting-check: {m}")
    return not problems


def check_write(go_path: str, cases_path: str, py_path: str = "") -> bool:
    """Pair 5: the stored lookup-hash form (LLD 4.3, 7.1 rule 5), the pure part of the write side.

    OpenBao's vault:v<N>:<base64 of 32 bytes> becomes v<N>:<base64>; N is 1..999999999 in ASCII
    digits without a leading zero; a stored form is read back to N; the transit form is refused;
    anything else is tampered. The fixture is hand-authored from the LLD; each language must give its
    answers and the two reports must be identical.
    """
    problems: list[str] = []
    fixture = _load(cases_path)
    docs = {"go": _load(go_path)}
    if py_path:
        docs["python"] = _load(py_path)
    want_stored = [(c["name"], c["stored"]) for c in fixture["stored_hmac"]]
    want_version = [(c["name"], c["version"]) for c in fixture["hmac_version"]]
    for lang, doc in docs.items():
        got = [(c["name"], c["stored"]) for c in doc["stored_hmac"]]
        if got != want_stored:
            bad = [(g, w) for g, w in zip(got, want_stored, strict=False) if g != w]
            problems.append(f"{lang}: stored_hmac: {len(bad)} differ from the fixture, first {bad[:1]} ({len(got)}/{len(want_stored)} reported)")
        got = [(c["name"], c["version"]) for c in doc["hmac_version"]]
        if got != want_version:
            bad = [(g, w) for g, w in zip(got, want_version, strict=False) if g != w]
            problems.append(f"{lang}: hmac_version: {len(bad)} differ from the fixture, first {bad[:1]} ({len(got)}/{len(want_version)} reported)")
    if py_path:
        for part in ("stored_hmac", "hmac_version"):
            if docs["go"][part] != docs["python"][part]:
                problems.append(f"{part}: go and python differ")
    for m in problems:
        print(f"  write-check: {m}")
    return not problems


CHECKS = {
    "gucset": check_gucset,
    "rls": check_rls,
    "envelope": check_envelope,
    "metrics": check_metrics,
    "migrate": check_migrate,
    "pgmetrics": check_pgmetrics,
    "whoami": check_whoami,
    "error_shape": check_error_shape,
    "problem_extensions": check_problem_extensions,
    "problem_field_codes": check_problem_field_codes,
    "problem_same": check_problem_same,
    "shared_metrics": check_shared_metrics,
    "trace_continuity": check_trace_continuity,
    "events_wire": check_events_wire,
    "events_raw": check_events_raw,
    "events_outbox": check_events_outbox,
    "encryption": check_encryption,
    "reader": check_reader,
    "classify": check_classify,
    "config": check_config,
    "keys": check_keys,
    "limits": check_limits,
    "wire": check_wire,
    "nesting": check_nesting,
    "write": check_write,
    "write-wire": check_write_wire,
    "erasure-wire": check_erasure_wire,
    "probe": check_probe,
    "env": check_env,
    "encmetrics": check_encmetrics,
}


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in CHECKS:
        print(f"usage: compare.py <{'|'.join(CHECKS)}> <args...>", file=sys.stderr)
        return 2
    name = sys.argv[1]
    ok = CHECKS[name](*sys.argv[2:])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
