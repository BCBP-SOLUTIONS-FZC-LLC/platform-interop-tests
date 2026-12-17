from __future__ import annotations

import json
from typing import Any

from platform_encryption import keys
from platform_encryption.errors import EncryptionError, reason_of

from probe.util import print_json


def run(args: list[str]) -> int:
    if len(args) < 1:
        raise SystemExit("write-check requires the cases JSON file")
    with open(args[0], encoding="utf-8") as f:
        cases = json.load(f)
    stored: list[dict[str, Any]] = []
    for c in cases["stored_hmac"]:
        try:
            out: str = keys.stored_hmac(c["input"])
        except EncryptionError as exc:
            out = str(reason_of(exc))
        stored.append({"name": c["name"], "stored": out})
    versions: list[dict[str, Any]] = []
    for c in cases["hmac_version"]:
        v: Any
        try:
            v = keys.hmac_version(c["input"])
        except EncryptionError as exc:
            v = str(reason_of(exc))
        versions.append({"name": c["name"], "version": v})
    print_json(
        {
            "language": "python",
            "check": "write-check",
            "protocol": "platform-encryption v1",
            "stored_hmac": stored,
            "hmac_version": versions,
        }
    )
    return 0
