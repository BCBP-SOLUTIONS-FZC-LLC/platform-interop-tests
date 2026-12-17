from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import uuid
from typing import Any

import httpx
from platform_encryption import keys, transit
from platform_encryption.errors import EncryptionError, InvalidInputError, reason_of

from probe.util import print_json


def _result(err: BaseException | None) -> str:
    return "" if err is None else str(reason_of(err))


def _key_name(template: str, tenant: str) -> tuple[str, BaseException | None]:
    try:
        parsed = uuid.UUID(tenant)
    except ValueError:
        return "", InvalidInputError("not a uuid")
    try:
        return keys.key_name(template, parsed), None
    except EncryptionError as exc:
        return "", exc


def _validate(template: str) -> BaseException | None:
    try:
        keys.validate_key_template(template)
    except EncryptionError as exc:
        return exc
    return None


def _unconfigured(
    name: str, configured: list[str], purpose: str, templates: dict[str, str]
) -> dict[str, Any]:
    hits: list[int] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        hits.append(1)
        return httpx.Response(200, json={"data": {"batch_results": [{"plaintext": "c2VjcmV0"}]}})

    out: dict[str, Any] = {"name": name, "configured": configured, "purpose": purpose}
    with tempfile.TemporaryDirectory() as tmp:
        token_file = os.path.join(tmp, "token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("s.fixture")
        with contextlib.redirect_stdout(sys.stderr):  # the library logs; stdout is the JSON
            try:
                client = transit.Client(
                    transit.Config(
                        addr="http://openbao.test",
                        mount="transit",
                        key_templates={keys.Purpose.parse(p): templates[p] for p in configured},
                        token_file=token_file,
                        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                        environment="local",
                        retries=0,
                    )
                )
            except EncryptionError as exc:
                out.update(result="constructor:" + _result(exc), reaches_openbao=False)
                return out
            try:
                binding = keys.Binding(
                    uuid.UUID("0b7d1c3e-5a2f-4e8b-9c41-3d6f8a2b71e1"),
                    keys.Purpose.parse(purpose),
                    "document_version",
                    uuid.UUID("7f3a9d52-6b84-4c1e-a0f7-5e2d8b9c41c2"),
                )
            except EncryptionError as exc:
                out.update(result="binding:" + _result(exc), reaches_openbao=False)
                return out
            err: BaseException | None = None
            try:
                res = client.decrypt_batch([keys.DecryptItem(binding, "vault:v1:AAAA")])
                err = res[0].error
            except EncryptionError as exc:
                err = exc
            client.close()
    out.update(result=_result(err), reaches_openbao=bool(hits))
    return out


def run(args: list[str]) -> int:
    if len(args) < 2:
        raise SystemExit("keys-check requires the golden/v1 directory and the cases JSON file")
    with open(os.path.join(args[0], "purposes.json"), encoding="utf-8") as f:
        golden = json.load(f)
    with open(args[1], encoding="utf-8") as f:
        cases = json.load(f)

    vectors = []
    for v in golden["vectors"]:
        name, err = _key_name(golden["templates"][v["purpose"]], v["tenant"])
        vectors.append(
            {"purpose": v["purpose"], "tenant": v["tenant"], "key_name": name, "result": _result(err)}
        )

    templates: list[dict[str, Any]] = []

    def add(source: str, template: str) -> None:
        templates.append(
            {"source": source, "template": template, "result": _result(_validate(template))}
        )

    for t in golden["invalid_templates"]:
        add("golden", t["template"])
    for purpose in ("documents", "records"):
        add("golden-valid", golden["templates"][purpose])
    for t in cases["valid_templates"]:
        add("valid", t)
    for t in cases["invalid_templates"]:
        add("invalid", t)

    sets = []
    for s in cases["sets"]:
        err: BaseException | None = None
        try:
            keys.validate_template_set({keys.Purpose.parse(p): t for p, t in s["templates"].items()})
        except EncryptionError as exc:
            err = exc
        sets.append({"name": s["name"], "result": _result(err)})

    names = []
    for k in cases["key_names"]:
        name, err = _key_name(k["template"], k["tenant"])
        names.append(
            {"template": k["template"], "tenant": k["tenant"], "key_name": name, "result": _result(err)}
        )

    unconfigured = [
        _unconfigured("golden", u["configured"], u["purpose"], golden["templates"])
        for u in golden["unconfigured_purpose"]
    ] + [
        _unconfigured(u["name"], u["configured"], u["purpose"], golden["templates"])
        for u in cases["unconfigured"]
    ]
    print_json(
        {
            "language": "python",
            "check": "keys-check",
            "protocol": "platform-encryption v1",
            "vectors": vectors,
            "templates": templates,
            "sets": sets,
            "key_names": names,
            "unconfigured": unconfigured,
        }
    )
    return 0
