from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from platform_encryption import keys, transit
from platform_encryption.errors import EncryptionError, reason_of

from probe.util import new_client, print_json

# Set by each language's HTTP stack, not by the library.
_TRANSPORT_HEADERS = {"host", "user-agent", "accept-encoding", "content-length", "connection"}


def _result(err: BaseException | None) -> str:
    return "" if err is None else str(reason_of(err))


class _Server:
    """A real local HTTP server that plays a scenario's scripted answers and records requests."""

    def __init__(self, script: list[dict[str, Any]], token: str) -> None:
        self.seen: list[dict[str, Any]] = []
        self._script = script
        self._lock = threading.Lock()
        self._n = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:  # silence the access log
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    parsed: Any = json.loads(raw)
                except ValueError:
                    parsed = None
                names = sorted(
                    k.lower() for k in self.headers if k.lower() not in _TRANSPORT_HEADERS
                )
                with outer._lock:
                    outer.seen.append(
                        {
                            "method": self.command,
                            "path": self.path.split("?")[0],
                            "headers": names,
                            "token_ok": self.headers.get("X-Vault-Token") == token,
                            "body": parsed,
                        }
                    )
                    i = min(outer._n, len(outer._script) - 1)
                    outer._n += 1
                if i < 0:
                    self.send_response(500)
                    self.end_headers()
                    return
                resp = outer._script[i]
                payload = (  # no "json" key: an empty body, as a 204 has
                    resp["raw"].encode()
                    if resp.get("raw")
                    else json.dumps(resp["json"]).encode()
                    if "json" in resp
                    else b""
                )
                if resp.get("pad_to") and len(payload) < resp["pad_to"]:
                    payload += b" " * (resp["pad_to"] - len(payload))  # exactly pad_to bytes
                self.send_response(resp["status"])
                for k, v in (resp.get("headers") or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "text/html" if resp.get("raw") else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = do_GET = do_PUT = do_DELETE = _handle  # noqa: N815

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(5)


def _scenario(sc: dict[str, Any], doc: dict[str, Any], token_file: str) -> dict[str, Any]:
    server = _Server(sc["script"], doc["token"])
    try:
        templates = {keys.Purpose.parse(p): t for p, t in doc["templates"].items()}
        retries = 1 if sc["retries"] is None else sc["retries"]  # the library's default is one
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
        row = uuid.UUID(doc["row"])
        items = [
            keys.DecryptItem(
                keys.Binding(
                    uuid.UUID(it["tenant"]),
                    keys.Purpose.parse(it.get("purpose") or sc["purpose"]),
                    doc["table"],
                    row,
                ),
                it["token"],
            )
            for it in sc["items"]
            for _ in range(it.get("repeat") or 1)  # an item may stand for `repeat` identical ones
        ]
        error: BaseException | None = None
        results: list[dict[str, str]] = []
        try:
            for r in client.decrypt_batch(items):
                plaintext = "" if r.error else base64.b64encode(r.plaintext or b"").decode()
                results.append({"plaintext": plaintext, "error": _result(r.error)})
        except EncryptionError as exc:
            error = exc
        client.close()
        return {
            "name": sc["name"],
            "requests": list(server.seen),
            "results": results,
            "error": _result(error),
        }
    finally:
        server.close()


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("wire-check requires the cases JSON file")
    with open(args[0], encoding="utf-8") as f:
        doc = json.load(f)
    with tempfile.TemporaryDirectory() as tmp:
        token_file = os.path.join(tmp, "token")
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(doc["token"])
        # The library logs failed calls to stdout; the probe's stdout is the JSON document.
        with contextlib.redirect_stdout(sys.stderr):
            scenarios = [_scenario(sc, doc, token_file) for sc in doc["scenarios"]]
    print_json(
        {
            "language": "python",
            "check": "wire-check",
            "protocol": "platform-encryption v1",
            "scenarios": scenarios,
        }
    )
    return 0
