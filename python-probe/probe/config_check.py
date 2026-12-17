from __future__ import annotations

import json
from typing import Any

from platform_encryption import config
from platform_encryption.errors import ConfigError, reason_of

from probe.util import print_json


def run(args: list[str]) -> int:
    if not args:
        raise SystemExit("config-check requires the cases JSON file")
    with open(args[0], encoding="utf-8") as f:
        doc = json.load(f)
    out: list[dict[str, Any]] = []
    for case in doc["cases"]:
        env = {**doc["base_env"], **case["set"]}
        for name in case["unset"]:
            env.pop(name, None)
        entry: dict[str, Any] = {"name": case["name"]}
        try:
            cfg = config.from_lookup(env.get)
        except ConfigError as exc:
            entry.update(ok=False, variable=config.variable_of(exc), reason=str(reason_of(exc)))
            out.append(entry)
            continue
        entry["ok"] = True
        entry["fields"] = {
            "addr": cfg.addr,
            "ca_file": cfg.ca_file,
            "auth_role": cfg.auth_role,
            "token_file": cfg.token_file,
            "mount": cfg.mount,
            "templates": {p.value: t for p, t in cfg.key_templates.items()},
            "timeout_us": None if cfg.timeout is None else round(cfg.timeout * 1_000_000),
            "retries": cfg.retries,
            "max_batch": cfg.max_batch,
            "max_batch_bytes": cfg.max_batch_bytes,
        }
        out.append(entry)
    print_json(
        {
            "language": "python",
            "check": "config-check",
            "protocol": "platform-encryption v1",
            "cases": out,
        }
    )
    return 0
