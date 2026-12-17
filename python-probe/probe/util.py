from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
from typing import Any


def print_json(value: dict[str, Any]) -> None:
    # sort_keys=False deliberately: some callers (hmac_check.run_sign) embed a verbatim
    # envelope's raw "data" payload, whose exact byte-level key order is part of what gets
    # HMAC-signed. Sorting keys here would silently re-order that payload relative to what was
    # actually signed, breaking cross-language signature verification for reasons that have
    # nothing to do with the actual contract being tested. Consumers that want stable diff
    # ordering should sort at the comparison layer instead (see run_interop.sh).
    json.dump(value, sys.stdout, indent=2, sort_keys=False)
    sys.stdout.write("\n")


def async_mode() -> bool:
    """``PROBE_PYTHON_ASYNC=1``: the transit checks drive ``transit.AsyncClient`` instead of ``transit.Client``."""
    return os.environ.get("PROBE_PYTHON_ASYNC") == "1"


class _SyncView:
    """A ``transit.AsyncClient`` through the synchronous surface the checks use: each awaitable result is
    run to completion on one private event loop, so the same scenarios and the same output serve both."""

    def __init__(self, client: Any) -> None:
        self._runner = asyncio.Runner()
        self._c = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._c, name)
        if not inspect.iscoroutinefunction(attr):
            return attr
        return lambda *a, **k: self._runner.run(attr(*a, **k))

    def close(self) -> None:
        try:
            self._runner.run(self._c.aclose())
        finally:
            self._runner.close()


def new_client(cfg: Any) -> Any:
    """The transit client the check runs against (sync, or async in async mode)."""
    from platform_encryption import transit

    return _SyncView(transit.new_async_client(cfg)) if async_mode() else transit.Client(cfg)


def new_http_client() -> Any:
    """An httpx client of the kind ``new_client`` accepts in ``Config.http_client``."""
    import httpx

    return httpx.AsyncClient() if async_mode() else httpx.Client()
