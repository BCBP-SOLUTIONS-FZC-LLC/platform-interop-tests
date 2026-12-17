from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import uuid
from typing import Any

from platform_encryption import keys, transit
from platform_encryption import probe as encryption
from platform_encryption.errors import reason_of

from probe.util import async_mode, new_client, print_json
from probe.wire_check import _Server


def _fixtures(sc: dict[str, Any]) -> dict[keys.Purpose, encryption.ProbeFixture]:
    out: dict[keys.Purpose, encryption.ProbeFixture] = {}
    for p, f in sc["fixtures"].items():
        purpose = keys.Purpose.parse(p)
        out[purpose] = encryption.ProbeFixture(
            ciphertext=f["ciphertext"],
            binding=keys.Binding(uuid.UUID(f["tenant"]), purpose, f["table"], uuid.UUID(f["row"])),
            sha256=bytes.fromhex(f["sha256"]),
        )
    return out


def _scenario(sc: dict[str, Any], doc: dict[str, Any], token_file: str) -> dict[str, Any]:
    server = _Server(sc["script"], doc["token"])
    try:
        templates = {keys.Purpose.parse(p): doc["templates"][p] for p in sc["purposes"]}
        retries = 1 if sc["retries"] is None else sc["retries"]  # the library's default is one
        client = new_client(
            transit.Config(
                addr=server.url,
                mount="transit",
                key_templates=templates,
                token_file=token_file,
                environment="local",
                retries=retries,
            )
        )
        mode = encryption.ProbeMode(sc["mode"])
        kwargs: dict[str, Any] = {
            "probe_tenant": uuid.UUID(sc["probe_tenant"]),
            "mode": mode,
            "fixtures": _fixtures(sc) or None,
        }
        if async_mode():  # the async probe on the async client, run on the view's own loop
            report = client._runner.run(encryption.aprobe(client._c, **kwargs))
        else:
            report = encryption.probe(client, **kwargs)
        client.close()
        return {
            "name": sc["name"],
            "requests": list(server.seen),
            "checks": [
                {"name": c.name, "result": c.result.value, "reason": c.reason} for c in report.checks
            ],
            "first_error": "" if report.first_error is None else str(reason_of(report.first_error)),
        }
    finally:
        server.close()


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("probe-check requires the cases JSON file")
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
            "check": "probe-check",
            "protocol": "platform-encryption v1",
            "scenarios": scenarios,
        }
    )
    return 0
