"""write-wire-check: the write side's requests as they go over the wire (encrypt, datakey/wrapped, hmac,
key read), from the public transit client against a real local HTTP server that plays scripted answers.
The Go probe's write-wire-check reports the same list (fixtures/encryption_write_wire_cases.json)."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import tempfile
import uuid
from typing import Any

from platform_encryption import keys, transit
from platform_encryption.errors import EncryptionError

from probe.util import new_client, print_json
from probe.wire_check import _result, _Server


def _scenario(sc: dict[str, Any], doc: dict[str, Any], token_file: str) -> dict[str, Any]:
    server = _Server(sc["script"], doc["token"])
    try:
        templates = {keys.Purpose.parse(p): t for p, t in doc["templates"].items()}
        retries = 1 if sc["retries"] is None else sc["retries"]
        client = new_client(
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
        pt = base64.b64decode(sc.get("plaintext_b64") or "")
        op = sc["op"]
        value, version = "", None
        error: BaseException | None = None
        try:
            if op in ("encrypt", "datakey_wrapped"):
                b = keys.Binding(tenant, keys.Purpose.parse(sc["purpose"]), doc["table"], uuid.UUID(doc["row"]))
                if op == "encrypt":
                    value = str(client.encrypt(b, pt))
                else:
                    wrapped, version = client.new_wrapped_key(b)
                    value = str(wrapped)
            elif op == "hmac":
                value = client.hmac(tenant, sc.get("key_version", 0), pt)
            elif op == "latest_version":
                version = client.latest_version(tenant)
            elif op == "check_key":
                version = client.check_key(tenant, keys.Purpose.parse(sc["purpose"]))
            else:
                raise SystemExit(f"unknown op {op!r}")
        except EncryptionError as exc:
            error = exc
        client.close()
        return {
            "name": sc["name"],
            "requests": list(server.seen),
            "result": {"value": value, "version": version},
            "error": _result(error),
        }
    finally:
        server.close()


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("write-wire-check requires the cases JSON file")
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
            "check": "write-wire-check",
            "protocol": "platform-encryption v1",
            "scenarios": scenarios,
        }
    )
    return 0
