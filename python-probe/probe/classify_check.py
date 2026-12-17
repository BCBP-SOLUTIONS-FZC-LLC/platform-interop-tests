from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import uuid
from typing import Any

import httpx
from platform_encryption import transit
from platform_encryption.errors import EncryptionError, reason_of, retryable
from platform_encryption.keys import Binding, DecryptItem, Purpose

from probe.util import print_json

# Answers of other operations (datakey, hmac, policy deletion, encrypt) that a decrypt call never
# receives; the Go probe skips the same names.
_OTHER = ("datakey-", "delete-", "hmac-", "encrypt-", "config-", "runtime-backup")


def _decrypt_answer(e: dict[str, Any]) -> bool:
    return not any(s.startswith(o) for s in e.get("seen_in", []) for o in _OTHER)


def _name(e: dict[str, Any]) -> str:
    seen = e.get("seen_in") or []
    return seen[0] if seen else f"{e['status']} {'|'.join(e['messages'])}"


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("classify-check requires the observed-errors JSON file")
    with open(args[0], encoding="utf-8") as f:
        entries = json.load(f)["entries"]

    current: dict[str, Any] = {}

    def handler(_req: httpx.Request) -> httpx.Response:
        e = current["e"]
        if e["item"]:
            msg = e["messages"][0] if e["messages"] else ""
            return httpx.Response(e["status"], json={"data": {"batch_results": [{"error": msg}]}})
        return httpx.Response(e["status"], json={"errors": e["messages"]})

    binding = Binding(
        uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"),
        Purpose.DOCUMENTS,
        "document_version",
        uuid.UUID("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"),
    )
    out: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        token_file = os.path.join(tmp, "token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("s.fixture")
        # The library logs the local-environment warning and every failed call (operation and
        # reason only) to stdout; the probe's stdout is the JSON document.
        with contextlib.redirect_stdout(sys.stderr):
            client = transit.Client(
                transit.Config(
                    addr="http://openbao.test",
                    mount="transit",
                    key_templates={Purpose.DOCUMENTS: "tender-document-{tenant_id}"},
                    token_file=token_file,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                    environment="local",
                    retries=0,
                )
            )
            for e in entries:
                if e["key_read"] or not _decrypt_answer(e):
                    continue
                current["e"] = e
                err: BaseException | None
                try:
                    res = client.decrypt_batch([DecryptItem(binding, "vault:v1:AAAA")])
                    err = res[0].error
                except EncryptionError as exc:
                    err = exc
                out.append(
                    {
                        "name": _name(e),
                        "status": e["status"],
                        "item": e["item"],
                        "reason": "" if err is None else str(reason_of(err)),
                        "retryable": err is not None and retryable(err),
                    }
                )
        client.close()
    print_json(
        {
            "language": "python",
            "check": "classify-check",
            "protocol": "platform-encryption v1",
            "entries": out,
        }
    )
    return 0
