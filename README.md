# platform-interop-tests

A shared cross-language regression harness for the three Go↔Python library pairs that stand
between the workspace's mixed Go/Python fleet and its shared Postgres/HTTP/SNS-SQS surfaces:

| # | Surface | Go | Python |
|---|---|---|---|
| 1 | Postgres access | `platform-pgcommon` | `platform-pgcommon-py` |
| 2 | HTTP/gRPC middleware | `platform-gincommon` | `platform-fastapicommon` |
| 3 | Event messaging | `platform-events` | `platform-eventcommon` |
| 5 | Envelope encryption (protocol v1) | `platform-encryption` | `platform-encryption-py` |

Each Python port was built by translating Go behavior rather than sharing code, so a load-bearing
detail (a GUC key, a header casing, a JSON field order, a SQLSTATE list) can drift silently. This
repo exists so that drift fails a build instead of surfacing in production. See
`COMPATIBILITY.md` at the workspace root for the full audit this harness backs, including which
items are genuinely proven here vs. verified by code inspection only.

## Layout

```
platform-interop-tests/
  docker-compose.yml       # Postgres (RLS-protected test table; also the shared outbox) + floci (SNS/SQS emulator, as in platform-events)
  docker/init-rls.sql      # schema + seed rows for pg-rls-check
  fixtures/
    gucset_cases.json      # pair 1 — GUCSet.Validate() table-driven cases
    migrations/            # pair 1 — tiny up/down migrations (2 is slow: pg_sleep) for pg-migrate-check
    migrations-failing/    # pair 1 — a migration that always fails, overlaid on migrations/ for the dirty-state round trip
    envelope_golden.json   # pair 3 — a real Go-emitted Envelope.JSON() capture
    hmac_vector.json        # pair 3 — a real Go-computed HMAC signature over the envelope above
    header_cases.json      # pair 2 — header validation/parsing test vectors
    identity_cases.json    # service/domain/environment/version identity vectors (gincommon registry ↔ frontend SDK)
    redaction_cases.json   # log redaction vectors (gincommon log_sanitizer.go ↔ fastapicommon ↔ frontend SDK)
    problem_bodies.json    # real gincommon and fastapicommon RFC 9457 responses + gincommon's decoding of each (frontend SDK /problem)
    events_wire_cases.json # pair 3 — events published over SNS/SQS: every envelope field, payload
                           #          shapes written as raw JSON literals (Go sends them byte for byte)
    events_raw_bodies.json # pair 3 — hand-crafted SQS bodies for the consumer differential
  go-probe/                # one Go binary, subcommands below
  encryption-probe/        # pair 5: its own Go module (platform-encryption needs a newer toolchain and platform-gincommon/v2); public API only
  python-probe/            # one Python package (`python -m probe`), mirroring subcommands
  ts-probe/                # pair 4: the frontend SDK (../react/platform-reactcommon) against both http-serve servers
  compare.py               # stdlib-only comparison logic, one function per check type
  run_interop.sh           # orchestrates: build both probes -> docker compose up -> run every
                            # check -> diff -> pass/fail report -> tear down
```

This repo is a **sibling** of the six libraries above, not nested inside any of them — it depends
on all six but none of them depend on it.

## Running locally

Requires this exact sibling layout on disk (matches the CI checkout in
`.github/workflows/interop.yml`):

```
XPertSharedLib/
  platform-events/
  platform-gincommon/
  platform-pgcommon/
  platform-interop-tests/   <- this repo
  python/
    platform-eventcommon/
    platform-fastapicommon/
    platform-pgcommon-py/
```

```bash
./run_interop.sh
```

Requires Go, `uv`, and Docker. Builds both probes, brings up Postgres + floci, runs every
check, prints a pass/fail table, tears down. Exits non-zero if anything fails.

Host ports default to Postgres 55432, floci 54566 and the two `http-serve` servers
18081 (Go) / 18082 (Python). Override them where another stack already holds one, and give the
compose project its own name to run beside another checkout:

```bash
COMPOSE_PROJECT_NAME=interop-mine INTEROP_POSTGRES_PORT=56432 INTEROP_FLOCI_PORT=56566 \
  INTEROP_GO_HTTP_PORT=18091 INTEROP_PY_HTTP_PORT=18092 ./run_interop.sh
```

`python-probe` resolves pgcommon-py and eventcommon in one environment, so eventcommon's own
`pgcommon` requirement must admit the pgcommon-py checkout: pgcommon-py 0.3.x needs an
eventcommon that allows `pgcommon<0.4` (eventcommon's main still pins `<0.3.0` until its
pgcommon-0.3 compatibility change merges; `uv sync` fails before any check runs otherwise).
pgcommon-py 0.3.0 itself requires `asyncpg>=0.30,<0.32`, mirrored by python-probe's floor.

## What each subcommand proves

| Subcommand | Pair | What it proves |
|---|---|---|
| `contracts-export` | — | **go-probe only, an export, not a check.** Prints gincommon's public contracts as JSON: the problem type registry (`PlatformTypes()`), the problem constants, `TypeForStatus` for every known status, and the transport header names. The frontend SDK (`platform-reactcommon`, `scripts/sync-contracts.ts`) generates its `contracts/` files from this output, so the browser uses exactly what services emit. Not run by `run_interop.sh` |
| `identity-check` | — | **go-probe only for now.** Runs every case in `identity_cases.json` through gincommon's registry identity rules (`IsDomain`, the service pattern, `NormalizeEnvironment`, then the trimmed build version or `unknown` through `CheckVersion`) and reports per case whether the result matches the fixture. The frontend SDK's `initializeCore` runs the same file. Not run by `run_interop.sh` yet: a Python identity-check would make it a pair check |
| `problem-bodies` | 2 | **A capture, not a check.** Both probes drive their real framework stack in-process (gincommon on Gin, fastapicommon on FastAPI) through the same eight error scenarios (validation-failed, not-found with a code, conflict with extension members, internal error, 401, unknown route, an `about:blank` status, server timeout), with a fixed `traceparent` and `x-request-id`. go-probe adds python-probe's captures (`--python`), decodes every body with gincommon's `problem.FromResponse` and prints `fixtures/problem_bodies.json`, which the frontend SDK's `/problem` parser must match. Regenerate: `python -m probe problem-bodies > py.json && go-probe problem-bodies --python py.json > fixtures/problem_bodies.json` |
| `ts-probe` (pair 4) | 4 | **The frontend SDK against both live servers.** Run by `run_interop.sh` with the SDK checkout's `tsx` (`../react/platform-reactcommon`, after `pnpm install`; or `INTEROP_SDK_DIR`). Uses the SDK's real `/http` and `/problem` code. **problem-decode**: every problem-bodies scenario, served by both `http-serve`s (under `/errors`; the unknown route at the root), parses to the same ProblemDetails in the SDK (instance, traceId and timestamp aside), never synthetic. **propagation**: the server received the SDK's `x-request-id` and joined its trace (`X-Trace-ID` = the traceparent's trace id); the session id and token reach the page origin; identity headers a caller sets never arrive. **cross-origin**: an allowlisted origin gets correlation but no token; any other origin gets no traceparent, `x-request-id`, `x-session-id` or `Authorization`. `http-serve` serves `/echo` for this |
| `encryption-check` | 5 | **`platform-encryption` protocol v1 in both languages, against its frozen golden fixtures** (`../platform-encryption/pkg/enctest/golden/v1`, or `INTEROP_ENCRYPTION_DIR`); needs no OpenBao. `encryption-probe` uses the public API only: an `envelope.Unwrap` through a fixed `keys.Decrypter` gives a `DataKey` for the golden key, then `SealPart`/`OpenPart` reproduce every sealed part of `objects.json` (length, SHA-256, tag, whole-object SHA-256, round trip); `Binding.ContextBase64` reproduces the `pe1:` context bytes of `contexts.json` and rejects every invalid case; `Token.Version`/`WrappedKey.Version` accept the valid tokens and answer `tampered` to every malformed one (`tokens.json`). python-probe (`probe/encryption.py`, through `platform-encryption-py`: `unwrap` with a fixed `Decrypter`, `seal_part`/`open_part`, `Binding.context_b64`, `Token`/`WrappedKey.version`) produces the same JSON shape (`objects`, `contexts`, `tokens`). `compare.py encryption` checks each output against the fixtures and the two against each other field for field. Without `platform-encryption-py` installed (see `enc-metrics-check`) the run says SKIP for Python and only the Go side is checked. Not covered: the rebind and hmac fixtures |
| `reader-check` | 5 | **The verifying `Reader` (R1-R3) in both languages, against `truncation.json`**; no OpenBao. Each vector seals its base object under the golden data key, applies one mutation to the sealed bytes (flipped tag or ciphertext, swapped, dropped, extra or half parts, a trailing byte, a final part shorter than the tag) or to the trusted `Expect` (size ±1, wrong SHA-256), and reads it through `envelope.Reader` / `platform_encryption.envelope.Reader`. The outcome is `verified` or the failure reason; `compare.py reader` requires the fixture's result for each of the 15 vectors, and the same result in both languages. A `Reader` that accepts a truncated or altered object fails here |
| `classify-check` | 5 | **Error classification of every recorded OpenBao decrypt answer, in both languages**; no OpenBao. Both probes replay the entries of platform-encryption's observed-errors testdata (`internal/core/classify/testdata/openbao_openbao_2.7.3-errors.json`: 207/400 item answers, whole-call 400s, the two `invalid ciphertext` texts of LLD-GAP 49) against a local HTTP stub through their public transit client (`transit.New` / `transit.Client`, `local` environment, token file) and report the bounded reason and the retry flag. `compare.py classify` requires the same reason and flag per entry in both languages, `tampered` for the four damaged-ciphertext answers, and `retryable` only for `engine_unavailable` and `timeout`. Key reads, datakey, hmac and policy-deletion answers are not replayed (the Python library makes no such call). The first run found that Go answered `protocol_error` where the LLD (PE-OQ-4) and Python answer `invalid_input` for an unrecognised whole-call 400 |
| `config-check` | 5 | **The LLD §12 environment variables, read by both libraries** (`pkg/config.FromLookup` and `platform_encryption.config.from_lookup`), over `fixtures/encryption_config_cases.json`: 139 hand-authored cases (trimming, empty means unset, token file in place of a role, one template, Go duration grammar, `Atoi` grammar and int64 overflow, the 0-5 retry range, the 16 MiB byte limit, and the order in which rules apply, which decides the variable a startup log names). Each language must produce the fixture's configuration, or a `config_invalid` error naming the fixture's variable, and the two must agree case for case. No OpenBao |
| `keys-check` | 5 | **Key templates, template sets, key names and purpose selection** from the golden `purposes.json` plus `fixtures/encryption_keys_cases.json`: valid and invalid templates (28 invalid shapes), `ValidateTemplateSet` (the erasure and document keys must differ, PE-D-8), key names for canonical, upper-case, zero and unparsable tenants, and a purpose that is not configured being refused before any request reaches the server. Hand-authored from the LLD rule |
| `write-check` | 5 | **The stored lookup-hash form** (`keys.StoredHMAC` / `HMACVersion`; `keys.stored_hmac` / `hmac_version`) over `fixtures/encryption_write_cases.json`: `vault:v<N>:<base64 of 32 bytes>` becomes `v<N>:<base64>`; N is 1..999999999 in ASCII digits with no leading zero; the transit form is refused when reading a stored hash; short, long, unpadded and non-base64 payloads and non-ASCII digits are `tampered`. No OpenBao. Hand-authored from the LLD. Field, rebind and erasure need a server and are covered by platform-encryption-py's own e2e suite, not here yet |
| `write-wire-check` | 5 | **The write side's requests over the wire** (`Encrypt`, `NewWrappedKey`, `HMAC`, `LatestVersion`/`CheckKey`; `encrypt`, `new_wrapped_key`, `hmac`, `latest_version`/`check_key`) over `fixtures/encryption_write_wire_cases.json`: 32 scenarios against a real local HTTP server that plays scripted answers. The fixture, hand-authored from LLD §7.1 and the pe1 formula, says which method, path and JSON body must arrive (including `bits: 256`, `key_version` only when pinned, the key-read `GET`) and how each call ends: version checks, a wrong-size HMAC, the five misconfigured-key shapes, a missing key (`404` with `{"errors":[]}`), `403`, retries. `datakey/plaintext` is not covered (its route is internal to each library). |
| `env-check` | 5 | **The "unknown is not local" rule** over `fixtures/encryption_env_cases.json`: explicit environment, then `APP_ENV`, then `ENVIRONMENT` (a blank name is not given); `http`, a token file and a supplied HTTP client are legal only locally; production needs a readable CA file with a certificate; address shape. No OpenBao call. An accepted production-shaped configuration needs a real CA certificate and is left to each repository's TLS suite. |
| (login) | 5 | **Not covered, by design of Go's public API:** `transit.New` fixes the login path to `auth/kubernetes/login` and reads the service-account JWT from `/var/run/secrets/kubernetes.io/serviceaccount/token`; the path override is an unexported option. The login classification (403 `access_denied`, any other failure `engine_unavailable`) and the missing/empty JWT rules are therefore pinned by each repository's own suite (Python: `tests/unit/test_transit_edges.py`, `tests/e2e/test_openbao.py`; Go: its conformance suite). A `WithJWTPath` option on Go's `transit` package would let a `login-check` run here. |
| `limits-check` | 5 | **Format limits** over `fixtures/encryption_limits_cases.json`: the constants (8 MiB parts, 16-byte tags, 2^20 parts, 64 GiB default, 8 TiB ceiling), `Reader` construction (zero `Expect`, negative size, the `max_object_size` option from 1 byte to the ceiling, a nil stream) and the bounds of `SealPart`/`OpenPart` (part numbers, 8 MiB parts, a sealed part above the limit, a short or damaged part, W2/W3). It found two Python divergences: an unvalidated `max_object_size` and `tampered` instead of `invalid_input` for an oversize sealed part |
| `wire-check` | 5 | **The decrypt requests each transit client sends, over real sockets** (`httptest` in Go, `http.server` in Python), against 28 scripted scenarios in `fixtures/encryption_wire_cases.json`: path (including a nested mount), JSON body (`batch_input` with the `pe1:` context computed from the specification, `partial_failure_response_code: 207`), malformed tokens never sent, mixed tenants refused, 207/400 per-item answers, retries on 5xx and 429, no retry on an unrecognised 400, **a redirect that is not followed**, **a 403 that is not re-sent**, **a decrypt answer of 24 MiB less one byte, exactly 24 MiB and one byte over (the answer cap)**, **127, 128, 129, 256 and 257 items (PE-D-BATCH: split into OpenBao calls of at most 128, in input order)**, and only `X-Vault-Token`, `Content-Type` and `Accept` with the configured token. Not covered: the login request, so the rule that a lease of 10 s or less is a `protocol_error` (Go has no public setting for the service-account token path; each repository's own tests pin it) and TLS |
| `nesting-check` | 5 | **One public call is one operation** over `fixtures/encryption_nesting_cases.json` (platform-encryption LLD-GAP 27). Each language runs a real `Unwrap` (which decrypts the wrapped key through `DecryptBatch`) and then a real `DecryptBatch` against a local HTTP server, and reports the `platform_encryption_operations_total` and `platform_encryption_duration_seconds` series its metrics hold. The unwrap must be counted once and its inner `decrypt_batch` not at all; the direct `decrypt_batch` once. Each language must match the fixture and the other. |
| `enc-metrics-check` | 5 | **The `platform_encryption_*` metric contract in both languages, no OpenBao.** `encryption-probe` (Go, through gincommon's public `obsregistry` and `MetricsGatherer`) and python-probe (through fastapicommon's registry and `fastapicommon.metrics`) each initialise metrics under a test identity, run the library's `InitMetrics` / `init_metrics`, and report: the three `platform_encryption_*` entries of the central registry as their own gincommon / fastapicommon carries it (type, tier, owner, status, unit, bucket preset, labels, allowed label values, help), the `library` label values, the `platform_dependency_request_seconds` help, the registration warnings, and the families exposed without a workload (`platform_library_info`). `compare.py encmetrics` requires both registries equal entry for entry (so a fastapicommon that was not re-vendored from gincommon fails here), every entry `approved` (owner `platform-encryption`), no warnings, `platform-encryption` and `platform-encryption-py` in the `library` vocabulary, the OpenBao transit operations named in the dependency help, and each side reporting its own `library` value. Not covered: the series themselves (they need an OpenBao transit fake in both languages); each library's own scrape test checks those against `metricslint`. `platform-encryption-py` is optional: `run_interop.sh` installs it into python-probe's environment (`uv pip install -e`, not a pyproject dependency, because uv resolves path dependencies at lock time) only when `python/platform-encryption-py` (or `INTEROP_ENCRYPTION_PY_DIR`) holds a `pyproject.toml`. Without it the Python run is skipped and `compare.py encmetrics` checks the Go side's contract alone, so an unpublished sibling cannot break every other repo's interop run. python-probe installs platform-fastapicommon as a non-editable path dependency; after changing fastapicommon run `uv sync --reinstall-package platform-fastapicommon` |
| `gucset-check` | 1 | Both languages' `GUCSet.Validate()` agree, for every case in `gucset_cases.json`, on accept/reject and on *which* error fired: user without tenant (`inconsistent`), tenant roles without tenant (`roles_without_tenant`), empty role, comma in a role (`invalid_role`), and a NUL in `user_id`/`tenant_id`/a role (`invalid_value`) — including each rule's precedence when several apply. Invalid values use NUL only: a lone surrogate or invalid UTF-8 decodes differently from JSON in Go and Python. python-probe maps every `pgcommon.IDENTITY_ERRORS` member and reports an unmapped one (or any unexpected exception) as `unknown:…` instead of crashing |
| `pg-rls-check` | 1 | A Go connection and a Python connection, each scoped to the same `tenant_id` under the *same* real Postgres RLS policy, see the *same* row set — in both standard (session-scoped `is_local=false`) and PgBouncer-simulated (transaction-scoped `is_local=true`) modes |
| `pg-migrate` | 1 | One `migrate.Runner` operation (`up`, `down N`, `steps N`, `version`, `force V`) in each language, reported as JSON — the building block `pg-migrate-check` drives |
| `pg-migrate-check` | 1 | **python-probe only, an orchestrator** (it runs both languages' `pg-migrate` and pgcommon-py's `pgcommon-migrate status` CLI as subprocesses, one fresh database per scenario, watching `pg_locks`/`pg_stat_activity` as the superuser); `compare.py migrate` holds the expectations. **roundtrip:** on one database and tracking table, Go applies 1–2 and Python's `version()`/CLI `status` read 2; Python applies 3 and Go reads 3; Python rolls back one and Go reads 2; a deliberately failing migration run by Go leaves the schema dirty at 4 for both, Python refuses (`dirty`) and recovers with `force 3`, then the same with the roles swapped; Go rolls everything back and Python reads "no version". **lock_keys:** for URL, `postgresql://`, keyword/value (plain, spaced and quoted, `PGDATABASE`-only), a percent-encoded path, a URL without a path (database from `?dbname=` or `PGDATABASE`), a custom table (Runner option, `x-migrations-table`, quoted `"schema"."table"`), the advisory-lock key each runner actually holds while migrating equals the other's and golang-migrate's key recomputed from (database name, schema, table). **serialisation:** a Go and a Python runner started together on one table (each language leading once) — the follower blocks on the leader's key, every migration is applied exactly once (each migration records who applied it), the final version is 3, clean. Go's runner takes the lock per migration and Python's for the whole run (pgcommon-py ARCHITECTURE.md § Divergences from Go), so a waiting Python runner applies the migrations a Go leader has not started yet; this is declared as `GO_LOCKS_PER_MIGRATION` in `compare.py`, and the check fails if it stops being true |
| `pg-metrics-check` | 1 | Tier 1 `platform_db_*` parity. Each probe calls `InitWithIdentity` / `init_with_identity` on a fresh registry, opens a real pool and runs one query (so every family is gatherable), then reports its registry (`pgmetrics.Registry()` / `pgcommon.metrics_registry.registry()`: name, type, tier, status, help, required/approved labels, allowed label values) and the registered families (type, help, label names in declared order — identity labels first; Go's const/variable split is not part of the contract — histogram buckets, and the values of `state`/`outcome`/`reason`). Everything must be equal except the Go label values pgcommon-py declares it cannot emit (`SKIPPED_IN_PYTHON`, e.g. `platform_db_pool_connections{state="constructing"}`); a declaration this check can observe must hold |
| `envelope-check` | 3 | Both languages parse a real Go-emitted envelope identically, field-for-field |
| `hmac-check` | 3 | Both languages reproduce and verify a real Go-computed HMAC signature over the same envelope |
| `hmac-sign` / `hmac-verify` | 3 | The *reverse* direction: python-probe signs, go-probe verifies — proving the check isn't one-directional |
| `metrics-check` | 3 | Tier 1 (`platform_*`) metric parity under the Enterprise Platform Observability Standard. Go reports every Tier 1 entry of `events.MetricsRegistry()` after a successful `events.InitMetrics`. Python reports the `platform_*` families `eventcommon.metrics.init_metrics` registers, plus `GO_ONLY_METRICS`, the Go metrics the port deliberately does not emit. Go's set must equal Python's plus `GO_ONLY_METRICS`. The removed pre-standard names (`events_*`, `outbox_*`, `sqs_*`) are not compared. A pre-standard eventcommon fails with an explicit "needs the port" message. |
| `events-publish` / `events-consume` | 3 | **Live SNS/SQS round trip, both directions** (`events-wire-check`). One language publishes every case of `events_wire_cases.json` through floci, the other consumes; `compare.py events_wire` checks every event arrived once with the same envelope fields (incl. Go's nanosecond `time`) and payload (Unicode, HTML characters, U+2028, existing escapes, integers beyond 64 bits, float literals, arrays, scalars, `null`, 150 KB), the routing attributes, the handler's trace ID / tenant GUC / baggage, and a span link to the producer's trace. Six scenarios per direction: single publish, HMAC signature attribute (signed by the producer, verified by the consumer), batch publish, Glue schema-registry codec, FIFO per-group order, FIFO batch + codec |
| `events-consume` on `events_raw_bodies.json` | 3 | **Consumer differential** (`events-raw-check`): 37 hand-crafted SQS bodies (unknown fields, missing / unusual `time`, mixed-case keys, SNS notification wrapper, `NaN`, NUL tenant, …) sent to a Go and a Python consumer: both handle or drop each body alike and hand the handler the same envelope |
| `events-outbox-enqueue` / `events-outbox-run` | 3 | **Shared outbox** (`events-outbox-check`): one language enqueues (half under one ordering key) into the outbox schema, the other language's runner publishes to SNS, the first consumes — every event handled, ordered-key events in enqueue order. Proves the two outbox schemas and migration tracking are one |
| `events-topology` / `events-send-raw` | — | Python-only helpers: create a topic + raw-delivery queue (FIFO with `--fifo`) and send the raw bodies |
| `header-check` | 2 | **Python-only.** `fastapicommon.auth.validation`'s functions against every case in `header_cases.json`. Go's equivalent logic (`internal/core/domain/validation.go`) is unexported and cannot be imported by this separate module — see "Known gaps" below |
| `http-serve` | 2 | A live minimal server in each language (`gincommon`/`fastapicommon`, real middleware, real OTel). `run_interop.sh` drives both with the same request and compares: `/whoami`'s parsed identity fields, both languages' 401 on the same error contract: the same RFC 9457 problem (`application/problem+json`; identical `type`, `title`, `status`, `detail`, `errorCode`, all required members, no `tenantId`; `instance`/`traceId`/`timestamp` may differ), both languages' 400 with field-error codes (`/problem-field-codes`, the next gincommon / fastapicommon release): the same body byte for byte but the `timestamp`, `code` only on the field error that sets it, both languages' 409 with RFC 9457 extension members (`/problem-extensions`, gincommon `v2.1.0`+ / fastapicommon `0.4.0`+): the same body byte for byte but the `timestamp`, with the extension members after the standard ones, sorted by name, and every standard-member or invalid name dropped, and end-to-end `traceparent` continuity in *both* call directions (`/call-other` propagates headers to the peer and echoes the peer's response) |

## Known gaps (see COMPATIBILITY.md for the full residual-risk list)

- **No Go `header-check` subcommand.** Go's header validation/parsing rules live in
  `platform-gincommon`'s unexported `internal/core/domain` package — Go's own module-privacy
  rules forbid a separate module (this one) from importing it. The contract is still verified,
  just only observably, through `http-serve`'s live HTTP surface, not as a fast pure-function
  check the way Python's `header-check` is.
- **Trace continuity is proven bidirectionally (Go→Python and Python→Go), not as a single 3-hop
  A→B→C chain in one request.** Each hop's propagation mechanism is proven symmetric and correct
  in both directions independently; a literal 3-hop chain would exercise the same mechanism
  twice in one request rather than prove anything new, but hasn't been built.

## CI

`.github/workflows/interop.yml` is a reusable `workflow_call` target — see the sibling `.github`
workflow snippet documented in COMPATIBILITY.md for how each of the six libraries' own CI calls
into it on every PR (checkout all seven repos as siblings using the layout above, then run
`./run_interop.sh`).
