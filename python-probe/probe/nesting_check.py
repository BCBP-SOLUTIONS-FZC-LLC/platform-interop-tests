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

from fastapicommon.metrics import MetricsOptions, init_metrics
from platform_encryption import envelope, keys, transit
from platform_encryption.init_metrics import init_metrics as init_encryption_metrics
from prometheus_client import CollectorRegistry

from probe.util import print_json


def run(args: list[str]) -> int:
    """Report what the operation counter and the duration histogram hold after a real ``unwrap``
    and a real ``decrypt_batch``: the same report as encryption-probe's ``nesting-check``.

    ``unwrap`` decrypts the wrapped key through ``decrypt_batch``; a public call is counted once,
    whatever it calls inside (Go's LLD-GAP 27), so the unwrap appears once and its inner
    ``decrypt_batch`` not at all, while the direct ``decrypt_batch`` appears once.
    """
    if len(args) != 1:
        raise SystemExit("usage: python -m probe nesting-check <cases.json>")
    with open(args[0], encoding="utf-8") as f:
        doc: dict[str, Any] = json.load(f)
    os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "none")

    registry = CollectorRegistry()
    init_metrics(
        MetricsOptions(service_name="interop-probe", domain="iam", environment="test"),
        registry=registry,
    )
    warnings = init_encryption_metrics(registry)
    if warnings:
        raise SystemExit(f"metrics registration warnings: {[w.metric for w in warnings]}")

    # The first decrypt answers with the data key (the unwrap), the second with the plaintext.
    calls = [0]
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            with lock:
                calls[0] += 1
                pt = doc["data_key_b64"] if calls[0] == 1 else doc["plaintext_b64"]
            payload = json.dumps({"data": {"batch_results": [{"plaintext": pt}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            token_file = os.path.join(tmp, "token")
            with open(token_file, "w", encoding="utf-8") as f:
                f.write(doc["token"])
            # The library logs to stdout (even at construction); the probe's stdout is the JSON.
            with contextlib.redirect_stdout(sys.stderr):
                purpose = keys.Purpose.parse(doc["purpose"])
                client = transit.Client(
                    transit.Config(
                        addr=f"http://127.0.0.1:{httpd.server_address[1]}",
                        mount=doc["mount"],
                        key_templates={purpose: doc["template"]},
                        token_file=token_file,
                        environment="local",
                        retries=0,
                    )
                )
                binding = keys.Binding(
                    uuid.UUID(doc["tenant"]), purpose, doc["table"], uuid.UUID(doc["row"])
                )
                with envelope.unwrap(client, binding, keys.WrappedKey(doc["wrapped_key"])):
                    pass
                res = client.decrypt_batch([keys.DecryptItem(binding, doc["token_text"])])
                client.close()
            if len(res) != 1 or res[0].error is not None:
                raise SystemExit("decrypt_batch did not succeed")
            if base64.b64encode(res[0].plaintext or b"").decode() != doc["plaintext_b64"]:
                raise SystemExit("decrypt_batch returned the wrong plaintext")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)

    operations: dict[str, int] = {}
    durations: dict[str, int] = {}
    for mf in registry.collect():
        for sample in mf.samples:
            lb = sample.labels
            if sample.name == "platform_encryption_operations_total":
                key = "|".join((lb["operation"], lb["outcome"], lb["reason"]))
                operations[key] = int(sample.value)
            elif sample.name == "platform_encryption_duration_seconds_count":
                durations[lb["operation"]] = int(sample.value)
    print_json(
        {
            "language": "python",
            "check": "nesting-check",
            "operations": operations,
            "durations": durations,
        }
    )
    return 0
