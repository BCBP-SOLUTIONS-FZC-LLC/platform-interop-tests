"""env-check: the platform's "unknown is not local" rule as each transit client applies it (no OpenBao call).
The Go probe's env-check reports the same list (fixtures/encryption_env_cases.json)."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile

from platform_encryption import keys, transit
from platform_encryption.errors import EncryptionError, reason_of

from probe.util import new_client, new_http_client, print_json


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("env-check requires the cases JSON file")
    with open(args[0], encoding="utf-8") as f:
        doc = json.load(f)
    out = []
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(sys.stderr):
        token_file = os.path.join(tmp, "token")
        empty_ca = os.path.join(tmp, "empty-ca.pem")
        for path, content in ((token_file, "s.t"), (empty_ca, "")):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
        for c in doc["cases"]:
            os.environ.pop("APP_ENV", None)
            os.environ.pop("ENVIRONMENT", None)
            os.environ.update(c.get("env") or {})
            ca = {"missing": os.path.join(tmp, "no-such-ca.pem"), "empty": empty_ca}.get(c.get("ca_file") or "", "")
            cfg = transit.Config(
                addr=c["addr"],
                mount="transit",
                key_templates={keys.Purpose.DOCUMENTS: "tender-document-{tenant_id}"},
                auth_role=c.get("auth_role") or "",
                token_file=token_file if c.get("token_file") else "",
                ca_file=ca,
                http_client=new_http_client() if c.get("http_client") else None,
                environment=c.get("environment"),
            )
            try:
                new_client(cfg).close()
                outcome = ""
            except EncryptionError as exc:
                outcome = str(reason_of(exc))
            out.append({"name": c["name"], "outcome": outcome})
    print_json({"language": "python", "check": "env-check", "protocol": "platform-encryption v1", "cases": out})
    return 0
