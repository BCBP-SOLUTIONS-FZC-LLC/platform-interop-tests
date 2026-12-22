from __future__ import annotations

import hashlib
import json
import os
import uuid
from typing import Any

from platform_encryption.envelope import open_part, seal_part, unwrap_for_resume
from platform_encryption.errors import EncryptionError, reason_of
from platform_encryption.keys import (
    Binding,
    DecryptItem,
    DecryptResult,
    Purpose,
    Token,
    WrappedKey,
)

from probe.util import print_json

# The wrapped key the fixtures carry; its value does not matter to the library, only that it is a
# vault:v<N>: token.
GOLDEN_WRAPPED = "vault:v1:Z29sZGVuLWZpeHR1cmU="


def _plaintext(n: int) -> bytes:
    """The fixtures' rule: byte[i] = (i*131 + 7) mod 256."""
    return bytes((i * 131 + 7) % 256 for i in range(n))


def _sum(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class _FixedDecrypter:
    """Answers every decrypt with one fixed key: how an outside program obtains a DataKey for
    known key bytes (the library has, by design, no constructor from raw key bytes)."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def decrypt_batch(self, items: list[DecryptItem]) -> list[DecryptResult]:
        return [DecryptResult(plaintext=bytes(self._key)) for _ in items]


def _load(directory: str, name: str) -> Any:
    with open(os.path.join(directory, name), encoding="utf-8") as f:
        return json.load(f)


def _klass(err: BaseException | None) -> str:
    """An error's kind the way the fixtures name it ("tampered", "invalid_input", ...)."""
    return "" if err is None else str(reason_of(err))


def _seal_object(
    key: bytes, binding: Binding, part_size: int, name: str, size: int
) -> dict[str, Any]:
    pt = _plaintext(size)
    parts: list[dict[str, Any]] = []
    object_bytes = b""
    opened = b""
    with unwrap_for_resume(_FixedDecrypter(key), binding, GOLDEN_WRAPPED) as dk:
        number, off = 1, 0
        while True:
            end = min(off + part_size, len(pt))
            sealed = seal_part(dk, number, pt[off:end])
            opened += open_part(dk, number, sealed)
            object_bytes += sealed
            parts.append(
                {
                    "number": number,
                    "sealed_len": len(sealed),
                    "sealed_sha256": _sum(sealed),
                    "tag_hex": sealed[-16:].hex(),
                }
            )
            off = end
            if off >= len(pt):
                break
            number += 1
    return {
        "name": name,
        "plaintext_size": size,
        "plaintext_sha256": _sum(pt),
        "part_count": len(parts),
        "parts": parts,
        "object_sha256": _sum(object_bytes),
        "opens_to_input": opened == pt,
    }


def _check_context(raw: dict[str, str]) -> dict[str, Any]:
    # Go decodes into a struct, so a field a fixture omits (the valid vectors have no name) is "".
    c = {k: raw.get(k, "") for k in ("name", "tenant", "purpose", "table", "row")}
    out: dict[str, Any] = {
        "id": "/".join((c["tenant"], c["purpose"], c["table"], c["row"])),
        "name": c["name"],
        "tenant": c["tenant"],
        "purpose": c["purpose"],
        "table": c["table"],
        "row": c["row"],
    }
    try:
        tenant = uuid.UUID(c["tenant"])
        row = uuid.UUID(c["row"])
    except ValueError:
        out["valid"], out["error"] = False, "invalid_input"
        return out
    try:
        binding = Binding(tenant, Purpose.parse(c["purpose"]), c["table"], row)
        context = binding.context_bytes()
        b64 = binding.context_b64()
    except EncryptionError as err:
        out["valid"], out["error"] = False, _klass(err)
        return out
    out["valid"], out["error"] = True, ""
    out["context_utf8"], out["context_base64"] = context.decode(), b64
    return out


def _version(kind: type[str], value: str) -> tuple[int, str]:
    try:
        return kind(value).version(), ""  # type: ignore[attr-defined]
    except EncryptionError as err:
        return 0, _klass(err)


def run(args: list[str]) -> int:
    """The Python side of platform-encryption protocol v1 against the frozen golden fixtures:
    the same document as encryption-probe's ``encryption-check`` (platform-encryption), for
    compare.py's ``encryption`` check."""
    if not args:
        raise SystemExit("encryption-check requires the golden/v1 directory")
    directory = args[0]
    obj = _load(directory, "objects.json")
    ctxs = _load(directory, "contexts.json")
    toks = _load(directory, "tokens.json")

    key = bytes.fromhex(obj["data_key_hex"])
    binding = Binding(
        uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"),
        Purpose.DOCUMENTS,
        "document_version",
        uuid.UUID("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"),
    )
    objects = [
        _seal_object(key, binding, obj["part_size"], v["name"], v["plaintext_size"])
        for v in obj["vectors"]
    ]
    contexts = [_check_context(c) for c in ctxs["vectors"] + ctxs["invalid"]]
    tokens = []
    for v in [t["value"] for t in toks["valid"]] + [
        t["value"] for t in toks["malformed"]
    ]:
        tv, terr = _version(Token, v)
        wv, werr = _version(WrappedKey, v)
        tokens.append(
            {
                "value": v,
                "token_version": tv,
                "token_error": terr,
                "wrapped_version": wv,
                "wrapped_error": werr,
            }
        )
    print_json(
        {
            "language": "python",
            "check": "encryption-check",
            "protocol": "platform-encryption v1",
            "objects": objects,
            "contexts": contexts,
            "tokens": tokens,
        }
    )
    return 0
