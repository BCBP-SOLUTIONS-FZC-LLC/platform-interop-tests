from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import uuid
from typing import Any

from platform_encryption import envelope
from platform_encryption.envelope import Expect, Reader, open_part, seal_part, unwrap_for_resume
from platform_encryption.errors import EncryptionError, reason_of
from platform_encryption.keys import Binding, Purpose

from probe.encryption import GOLDEN_WRAPPED, _FixedDecrypter
from probe.util import print_json


def _result(err: BaseException | None) -> str:
    return "" if err is None else str(reason_of(err))


def _mutate(sealed: bytes, how: str) -> bytes:
    out = bytearray(sealed)
    if how == "none":
        return bytes(out)
    if how == "flip_first":
        out[0] ^= 0xFF
    elif how == "flip_last":
        out[-1] ^= 0xFF
    elif how == "truncate_to_15":
        return bytes(out[:15])
    elif how == "empty":
        return b""
    elif how == "drop_first_byte":
        return bytes(out[1:])
    elif how == "pad_to_sealed_plus_1":
        return bytes(envelope.SEALED_PART_SIZE + 1)
    return bytes(out)


def run(args: list[str]) -> int:
    # The library logs failed operations to stdout; the probe's stdout is the JSON document.
    with contextlib.redirect_stdout(sys.stderr):
        document = _run(args)
    print_json(document)
    return 0


def _run(args: list[str]) -> dict[str, Any]:
    if len(args) < 2:
        raise SystemExit("limits-check requires the golden/v1 directory and the cases JSON file")
    with open(os.path.join(args[0], "truncation.json"), encoding="utf-8") as f:
        key = bytes.fromhex(json.load(f)["data_key_hex"])
    with open(args[1], encoding="utf-8") as f:
        cases = json.load(f)
    binding = Binding(
        uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"),
        Purpose.DOCUMENTS,
        "document_version",
        uuid.UUID("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"),
    )

    def new_key() -> envelope.DataKey:
        return unwrap_for_resume(_FixedDecrypter(key), binding, GOLDEN_WRAPPED)

    readers: list[dict[str, Any]] = []
    for c in cases["reader"]:
        dk = new_key()
        sha = bytes([1]) + bytes(31) if c["sha256"] == "nonzero" else bytes(32)
        kwargs = {} if c["max_object_size"] is None else {"max_object_size": c["max_object_size"]}
        stream = None if c["stream"] == "nil" else io.BytesIO(b"")
        err: BaseException | None = None
        try:
            reader = Reader(dk, stream, Expect(c["size"], sha), **kwargs)  # type: ignore[arg-type]
            reader.close()
        except EncryptionError as exc:
            err = exc
        dk.close()
        readers.append({"name": c["name"], "result": _result(err)})

    steps: list[dict[str, Any]] = []
    for case in cases["steps"]:
        dk = new_key()
        results: list[str] = []
        for s in case["steps"]:
            err = None
            if s["op"] == "seal":
                try:
                    seal_part(dk, s["part"], (s["fill"] * s["len"]).encode())
                except EncryptionError as exc:
                    err = exc
            elif s["op"] == "open":
                sealed = seal_part(dk, s["sealed_at"], b"d" * s["len"])
                try:
                    open_part(dk, s["part"], _mutate(sealed, s["mutate"]))
                except EncryptionError as exc:
                    err = exc
            else:
                raise SystemExit(f"unknown step op {s['op']!r}")
            results.append(_result(err))
        dk.close()
        steps.append({"name": case["name"], "results": results})

    return {
        "language": "python",
        "check": "limits-check",
        "protocol": "platform-encryption v1",
        "constants": {
            "part_size": envelope.PART_SIZE,
            "tag_size": envelope.TAG_SIZE,
            "sealed_part_size": envelope.SEALED_PART_SIZE,
            "max_parts": envelope.MAX_PARTS,
            "default_max_object_size": envelope.DEFAULT_MAX_OBJECT_SIZE,
            "max_object_size_ceiling": envelope.MAX_OBJECT_SIZE_CEILING,
        },
        "reader": readers,
        "steps": steps,
    }
