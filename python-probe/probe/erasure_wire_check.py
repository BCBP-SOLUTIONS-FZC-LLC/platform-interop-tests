from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from typing import Any

from platform_encryption import erasure, keys, transit
from platform_encryption.errors import EncryptionError

from probe.util import print_json
from probe.wire_check import _result, _Server

# The tenant the register records name, whatever tenant the call is made for (a zero-tenant scenario is
# refused for the zero tenant before the records are looked at).
_RECORD_TENANT = uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1")


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _records(sc: dict[str, Any], doc: dict[str, Any], d: erasure.Destroyer) -> list[erasure.RegisterRecord]:
    approved, confirmed = _time(doc["approved_at"]), _time(doc["confirmed_at"])
    names = d.key_names(_RECORD_TENANT)
    specs = sc.get("records")
    tenant = uuid.UUID(sc["tenant"])
    if specs is None:
        if sc["op"] != "destroy":
            return []
        return [
            erasure.RegisterRecord(
                id=uuid.UUID(doc["ids"][p.value]),
                tenant=tenant,
                purpose=p,
                key_name=d.key_names(tenant)[p] if tenant.int else "",
                operation=erasure.OPERATION_DESTROY,
                reason="tenant_departure",
                authorized_by=uuid.UUID(doc["authorized_by"]),
                approved_at=approved,
            )
            for p in (keys.Purpose.RECORDS, keys.Purpose.DOCUMENTS)
        ]
    out: list[erasure.RegisterRecord] = []
    for spec in specs:
        purpose = keys.Purpose.parse(spec["purpose"])
        rec = erasure.RegisterRecord(
            id=uuid.UUID(doc["ids"][spec["purpose"]]),
            tenant=_RECORD_TENANT,
            purpose=purpose,
            key_name=names[purpose],
            operation=erasure.OPERATION_DESTROY,
            reason="tenant_departure",
            authorized_by=uuid.UUID(doc["authorized_by"]),
            approved_at=approved,
            confirmed_at=confirmed if sc["op"] == "reapply" and spec.get("mutate") != "unconfirmed" else None,
        )
        mutate = spec.get("mutate")
        if mutate == "key_name":
            rec = dataclasses.replace(rec, key_name="tender-erasure-other")
        elif mutate == "operation":
            rec = dataclasses.replace(rec, operation="delete")
        elif mutate == "future":
            rec = dataclasses.replace(rec, approved_at=datetime(2999, 1, 1, tzinfo=UTC))
        elif mutate == "zero_authorized_by":
            rec = dataclasses.replace(rec, authorized_by=uuid.UUID(int=0))
        out.append(rec)
    return out


def _scenario(sc: dict[str, Any], doc: dict[str, Any], token_file: str) -> dict[str, Any]:
    server = _Server(sc["script"], doc["token"])
    try:
        templates = {keys.Purpose.parse(p): t for p, t in doc["templates"].items()}
        retries = 1 if sc["retries"] is None else sc["retries"]  # the library's default is one
        d = erasure.Destroyer(
            transit.Config(
                addr=server.url,
                mount=sc["mount"],
                key_templates=templates,
                token_file=token_file,
                environment="local",
                retries=retries,
            )
        )
        tenant = uuid.UUID(sc["tenant"])
        records = _records(sc, doc, d)
        error: BaseException | None = None
        results: list[erasure.Destroyed] = []
        exists: dict[keys.Purpose, bool] | None = None
        try:
            if sc["op"] == "destroy":
                results = d.destroy(tenant, records)
                error = erasure.first_error(results)
            elif sc["op"] == "reapply":
                results = d.reapply(records)
                error = erasure.first_error(results)
            elif sc["op"] == "exists":
                exists = d.exists(tenant)
            else:
                raise SystemExit(f"unknown op {sc['op']!r}")
        except EncryptionError as exc:
            error = exc
        d.close()
        return {
            "name": sc["name"],
            "requests": list(server.seen),
            "results": [
                {
                    "purpose": r.purpose.value,
                    "confirmed": r.confirmed,
                    "already_absent": r.already_absent,
                    "found_present": r.found_present,
                    "error": _result(r.error),
                }
                for r in results
            ],
            "exists": None if exists is None else {p.value: v for p, v in exists.items()},
            "error": _result(error),
        }
    finally:
        server.close()


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("erasure-wire-check requires the cases JSON file")
    with open(args[0], encoding="utf-8") as f:
        doc = json.load(f)
    with tempfile.TemporaryDirectory() as tmp:
        token_file = os.path.join(tmp, "token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(doc["token"])
        with contextlib.redirect_stdout(sys.stderr):  # the library logs failed calls to stdout
            scenarios = [_scenario(sc, doc, token_file) for sc in doc["scenarios"]]
    print_json(
        {
            "language": "python",
            "check": "erasure-wire-check",
            "protocol": "platform-encryption v1",
            "scenarios": scenarios,
        }
    )
    return 0
