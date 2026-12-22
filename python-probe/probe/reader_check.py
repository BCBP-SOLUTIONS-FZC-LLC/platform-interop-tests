from __future__ import annotations

import hashlib
import contextlib
import io
import json
import os
import sys
from typing import Any

from platform_encryption.envelope import Expect, Reader, seal_part, unwrap_for_resume
from platform_encryption.errors import EncryptionError, reason_of
from platform_encryption.keys import Binding, Purpose

from probe.encryption import GOLDEN_WRAPPED, _FixedDecrypter, _plaintext
from probe.util import print_json


def _read_mutated(
    key: bytes, binding: Binding, part_size: int, size: int, m: dict[str, Any]
) -> str:
    pt = _plaintext(size)
    with unwrap_for_resume(_FixedDecrypter(key), binding, GOLDEN_WRAPPED) as dk:
        parts: list[bytes] = []
        number, off = 1, 0
        while True:
            end = min(off + part_size, len(pt))
            parts.append(seal_part(dk, number, pt[off:end]))
            off = end
            if off >= len(pt):
                break
            number += 1

        exp_size = size
        digest = bytearray(hashlib.sha256(pt).digest())
        op = m["op"]
        if op == "none":
            pass
        elif op == "flip_tag":
            p = bytearray(parts[m["part"] - 1])
            p[-1] ^= 0xFF
            parts[m["part"] - 1] = bytes(p)
        elif op == "flip_ciphertext":
            p = bytearray(parts[m["part"] - 1])
            p[0] ^= 0xFF
            parts[m["part"] - 1] = bytes(p)
        elif op == "swap_parts":
            a, b = m["a"] - 1, m["b"] - 1
            parts[a], parts[b] = parts[b], parts[a]
        elif op == "drop_part":
            del parts[m["part"] - 1]
        elif op == "drop_last_part":
            parts.pop()
        elif op == "extra_part":
            parts.append(parts[0])
        elif op == "trailing_byte":
            parts.append(b"\x00")
        elif op == "truncate_mid_part":
            parts[m["part"] - 1] = parts[m["part"] - 1][: len(parts[m["part"] - 1]) // 2]
        elif op == "short_final":
            parts[-1] = parts[-1][: m["bytes"]]
        elif op == "wrong_size":
            exp_size += m["delta"]
        elif op == "wrong_sha256":
            digest[0] ^= 0xFF
        else:
            raise ValueError(f"unknown mutation op {op!r}")

        try:
            reader = Reader(dk, io.BytesIO(b"".join(parts)), Expect(exp_size, bytes(digest)))
        except EncryptionError as err:
            return str(reason_of(err))
        try:
            with reader:
                while reader.read(1 << 20):
                    pass
                if not reader.verified:
                    return "not_verified"
        except EncryptionError as err:
            return str(reason_of(err))
    return "verified"


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("reader-check requires the golden/v1 directory")
    with open(os.path.join(args[0], "truncation.json"), encoding="utf-8") as f:
        fx = json.load(f)
    key = bytes.fromhex(fx["data_key_hex"])
    import uuid

    binding = Binding(
        uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"),
        Purpose.DOCUMENTS,
        "document_version",
        uuid.UUID("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"),
    )
    # The library logs every failed open (operation and reason only, no secret) to stdout; the
    # probe's stdout is the JSON document, so those lines go to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        vectors = [
            {
                "name": v["name"],
                "result": _read_mutated(
                    key, binding, fx["part_size"], v["base_plaintext_size"], v["mutation"]
                ),
            }
            for v in fx["vectors"]
        ]
    print_json(
        {
            "language": "python",
            "check": "reader-check",
            "protocol": "platform-encryption v1",
            "vectors": vectors,
        }
    )
    return 0
