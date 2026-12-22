#!/usr/bin/env bash
# Orchestrates the full cross-language compatibility check: brings up shared infra (Postgres +
# floci), builds/runs both probes, diffs their outputs against the fixtures and against
# each other, prints a pass/fail table, and tears everything down. Exits non-zero if any check
# fails. See README.md for what each check proves and docs/gaps.md (COMPATIBILITY.md at the
# workspace root) for the full audit this harness backs.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FIXTURES="$ROOT/fixtures"
GO_PROBE_DIR="$ROOT/go-probe"
PY_PROBE_DIR="$ROOT/python-probe"
GO_PROBE_BIN="$ROOT/.build/go-probe"
COMPOSE_STARTED=0
GO_SERVER_PID=""
PY_SERVER_PID=""

# Host ports are overridable, for a machine where another stack already holds a default.
PG_PORT="${INTEROP_POSTGRES_PORT:-55432}"
AWS_PORT="${INTEROP_FLOCI_PORT:-54566}"
export INTEROP_POSTGRES_PORT="$PG_PORT" INTEROP_FLOCI_PORT="$AWS_PORT"
GO_HTTP_PORT="${INTEROP_GO_HTTP_PORT:-18081}"
PY_HTTP_PORT="${INTEROP_PY_HTTP_PORT:-18082}"

# Checks for behaviour that needs a release in both languages run only when the checked-out
# libraries have it: callers run this harness from main, so an unconditional check would fail
# every PR until both libraries merge. Drop these gates once both are released.
SIBLINGS="$(cd "$ROOT/.." && pwd)"
HAS_BINDING_PARITY=0
grep -qs DetailNotObject "$SIBLINGS/platform-gincommon/internal/adapter/inbound/http/middleware/binding.go" \
  && grep -qs DETAIL_NOT_OBJECT "$SIBLINGS/python/platform-fastapicommon/src/fastapicommon/problem/validation.py" \
  && HAS_BINDING_PARITY=1
HAS_SHARED_METRICS=0
grep -qs bucketsOf "$SIBLINGS/platform-gincommon/pkg/gincommon/metrics_api.go" \
  && grep -qs platform_collector_for "$SIBLINGS/python/platform-fastapicommon/src/fastapicommon/metrics/api.py" \
  && grep -qs platform_collector_for "$SIBLINGS/python/platform-eventcommon/src/eventcommon/metrics.py" \
  && HAS_SHARED_METRICS=1

PASS=0
FAIL=0
declare -a FAILURES=()

pass() { PASS=$((PASS + 1)); echo "  PASS: $1"; }
fail() { FAIL=$((FAIL + 1)); FAILURES+=("$1"); echo "  FAIL: $1"; }

# Kill a background server and its descendants: PY_SERVER_PID is the subshell around
# `uv run python ...`, so killing it alone orphans the Python server, which keeps the port
# and answers the next run's requests with stale code.
kill_tree() {
  local child
  for child in $(pgrep -P "$1" 2>/dev/null); do kill_tree "$child"; done
  kill "$1" 2>/dev/null
}

cleanup() {
  [ -n "$GO_SERVER_PID" ] && kill_tree "$GO_SERVER_PID"
  [ -n "$PY_SERVER_PID" ] && kill_tree "$PY_SERVER_PID"
  if [ "$COMPOSE_STARTED" = "1" ]; then
    (cd "$ROOT" && docker compose down -v) >/dev/null 2>&1
  fi
}
trap cleanup EXIT

echo "== Building go-probe =="
mkdir -p "$ROOT/.build"
# Build from a copy whose import paths and require/replace lines match the module path each
# sibling checkout declares (e.g. .../platform-pgcommon/v2 from v2.0.0 on). The probe then builds
# against any mix of major versions — one library's PR moving to /vN while the others' main is
# still v1 — so a cross-repo major bump cannot deadlock this check. The copy's replace targets
# are absolute (the copy sits at a different depth than go-probe/).
GO_PROBE_SRC="$ROOT/.build/go-probe-src"
rm -rf "$GO_PROBE_SRC" && mkdir -p "$GO_PROBE_SRC" && cp "$GO_PROBE_DIR"/*.go "$GO_PROBE_DIR"/go.mod "$GO_PROBE_SRC"/ \
  || { echo "go-probe build failed: cannot copy sources"; exit 1; }
for lib in platform-events platform-gincommon platform-pgcommon; do
  base="github.com/BCBP-SOLUTIONS-FZC-LLC/$lib"
  dir="$(cd "$ROOT/../$lib" 2>/dev/null && pwd)" \
    || { echo "go-probe build failed: sibling checkout ../$lib not found"; exit 1; }
  actual=$(awk '$1 == "module" { print $2; exit }' "$dir/go.mod")
  case "$actual" in
    "$base") ;;
    "$base"/v[2-9]|"$base"/v[1-9][0-9])
      echo "  $lib declares $actual"
      major=${actual##*/v}
      perl -pi -e 's#"\Q'"$base"'\E/#"'"$actual"'/#g' "$GO_PROBE_SRC"/*.go
      perl -pi -e 's#^(\s+)\Q'"$base"'\E\s+v\S+#${1}'"$actual"' v'"$major"'.0.0#' "$GO_PROBE_SRC/go.mod" ;;
    *) echo "go-probe build failed: ../$lib/go.mod declares '${actual}', want ${base}[/vN]"; exit 1 ;;
  esac
  perl -pi -e 's#^replace \Q'"$base"'\E => \S+#replace '"$actual"' => '"$dir"'#' "$GO_PROBE_SRC/go.mod"
done
(cd "$GO_PROBE_SRC" && GOFLAGS=-mod=mod GOSUMDB=off GOTOOLCHAIN=local go build -o "$GO_PROBE_BIN" .) \
  || { echo "go-probe build failed"; exit 1; }

echo "== Syncing python-probe =="
(cd "$PY_PROBE_DIR" && uv sync --quiet) || { echo "python-probe sync failed"; exit 1; }
PY_RUN=(uv run --project "$PY_PROBE_DIR" python -m probe)

# platform-encryption-py is optional: it is installed into python-probe's environment only when its
# checkout is a Python project (a missing or empty checkout skips the Python side of pair 5, so a
# sibling that is not published yet cannot break every other repo's interop run). It is not a
# pyproject dependency: uv resolves path dependencies at lock time, so a missing path fails `uv sync`.
ENC_PY_DIR="${INTEROP_ENCRYPTION_PY_DIR:-$ROOT/../python/platform-encryption-py}"
HAVE_ENC_PY=0
if [ -f "$ENC_PY_DIR/pyproject.toml" ]; then
  (cd "$PY_PROBE_DIR" && uv pip install --quiet -e "$ENC_PY_DIR") \
    && HAVE_ENC_PY=1 || { echo "platform-encryption-py install failed"; exit 1; }
else
  echo "  SKIP: no platform-encryption-py project at $ENC_PY_DIR (set INTEROP_ENCRYPTION_PY_DIR): the Python side of pair 5 is not run"
fi

echo "== Bringing up Postgres + floci =="
(cd "$ROOT" && docker compose up -d) || { echo "docker compose up failed"; exit 1; }
COMPOSE_STARTED=1
# Over TCP, not the Unix socket: the image's entrypoint first runs a temporary server for the init
# scripts, on the socket only, then restarts. A socket check passes on that temporary server, and the
# first connection then hits the restart ("connection reset by peer", CI run 45454691608).
echo -n "waiting for postgres..."
pg_ready=0
for _ in $(seq 1 60); do
  if (cd "$ROOT" && docker compose exec -T postgres pg_isready -h 127.0.0.1 -U postgres -d interop) >/dev/null 2>&1; then
    pg_ready=1
    break
  fi
  echo -n "."
  sleep 1
done
[ "$pg_ready" = 1 ] || { echo " not ready after 60 s"; exit 1; }
echo " ready"

DSN="postgres://interop_app:interop_app@localhost:${PG_PORT}/interop"

# --- pair 1: gucset-check ---
echo
echo "== pair 1: gucset-check =="
"$GO_PROBE_BIN" gucset-check "$FIXTURES/gucset_cases.json" > "$ROOT/.build/go_gucset.json" 2>"$ROOT/.build/go_gucset.err" \
  && pass "go-probe gucset-check ran" || fail "go-probe gucset-check crashed: $(cat "$ROOT/.build/go_gucset.err")"
"${PY_RUN[@]}" gucset-check "$FIXTURES/gucset_cases.json" > "$ROOT/.build/py_gucset.json" 2>"$ROOT/.build/py_gucset.err" \
  && pass "python-probe gucset-check ran" || fail "python-probe gucset-check crashed: $(cat "$ROOT/.build/py_gucset.err")"
python3 "$ROOT/compare.py" gucset "$ROOT/.build/go_gucset.json" "$ROOT/.build/py_gucset.json" \
  && pass "gucset-check: Go and Python agree on every case" \
  || fail "gucset-check: Go/Python disagree (see output above)"

# --- pair 1: pg-rls-check (standard + pgbouncer, two tenants) ---
echo
echo "== pair 1: pg-rls-check =="
for mode in standard pgbouncer; do
  for tenant in acme globex; do
    "$GO_PROBE_BIN" pg-rls-check --dsn "$DSN" --mode "$mode" --tenant-id "$tenant" \
      > "$ROOT/.build/go_rls_${mode}_${tenant}.json" 2>"$ROOT/.build/go_rls_${mode}_${tenant}.err" \
      && pass "go-probe pg-rls-check mode=$mode tenant=$tenant ran" \
      || fail "go-probe pg-rls-check mode=$mode tenant=$tenant crashed: $(cat "$ROOT/.build/go_rls_${mode}_${tenant}.err")"
    "${PY_RUN[@]}" pg-rls-check --dsn "$DSN" --mode "$mode" --tenant-id "$tenant" \
      > "$ROOT/.build/py_rls_${mode}_${tenant}.json" 2>"$ROOT/.build/py_rls_${mode}_${tenant}.err" \
      && pass "python-probe pg-rls-check mode=$mode tenant=$tenant ran" \
      || fail "python-probe pg-rls-check mode=$mode tenant=$tenant crashed: $(cat "$ROOT/.build/py_rls_${mode}_${tenant}.err")"
    python3 "$ROOT/compare.py" rls "$ROOT/.build/go_rls_${mode}_${tenant}.json" "$ROOT/.build/py_rls_${mode}_${tenant}.json" \
      && pass "pg-rls-check mode=$mode tenant=$tenant: identical visible row sets" \
      || fail "pg-rls-check mode=$mode tenant=$tenant: row sets differ"
  done
done

# --- pair 1: pg-migrate-check (Go and Python migration runners on shared databases) ---
# python-probe's pg-migrate-check orchestrates: it runs go-probe's and its own pg-migrate (one
# Runner operation each) and pgcommon-py's `pgcommon-migrate status` CLI against one fresh
# database per scenario, as the postgres superuser watches pg_locks / pg_stat_activity, and
# reports raw observations. compare.py holds the expectations, one pass/fail per scenario.
echo
echo "== pair 1: pg-migrate-check =="
"${PY_RUN[@]}" pg-migrate-check --go-probe "$GO_PROBE_BIN" --pg-port "$PG_PORT" \
  --migrations "$FIXTURES/migrations" --failing-dir "$FIXTURES/migrations-failing" --work-dir "$ROOT/.build" \
  > "$ROOT/.build/pg_migrate.json" 2>"$ROOT/.build/pg_migrate.err" \
  && pass "pg-migrate-check orchestrator ran" \
  || fail "pg-migrate-check orchestrator crashed: $(tail -20 "$ROOT/.build/pg_migrate.err")"
python3 "$ROOT/compare.py" migrate "$ROOT/.build/pg_migrate.json" roundtrip \
  && pass "pg-migrate-check roundtrip: each runner reads, refuses (dirty) and force-recovers what the other wrote" \
  || fail "pg-migrate-check roundtrip: Go/Python runners disagree on shared migration state"
python3 "$ROOT/compare.py" migrate "$ROOT/.build/pg_migrate.json" lock_keys \
  && pass "pg-migrate-check lock_keys: Go and Python hold the same advisory-lock key for every DSN/table variant" \
  || fail "pg-migrate-check lock_keys: Go and Python lock different keys"
python3 "$ROOT/compare.py" migrate "$ROOT/.build/pg_migrate.json" serialisation \
  && pass "pg-migrate-check serialisation: concurrent Go/Python runners serialise, every migration applied once" \
  || fail "pg-migrate-check serialisation: concurrent Go/Python runners did not serialise"

# --- pair 1: pg-metrics-check (Tier 1 platform_db_* registry + registered families) ---
echo
echo "== pair 1: pg-metrics-check =="
"$GO_PROBE_BIN" pg-metrics-check --dsn "$DSN" > "$ROOT/.build/go_pgmetrics.json" 2>"$ROOT/.build/go_pgmetrics.err" \
  && pass "go-probe pg-metrics-check ran" || fail "go-probe pg-metrics-check crashed: $(cat "$ROOT/.build/go_pgmetrics.err")"
"${PY_RUN[@]}" pg-metrics-check --dsn "$DSN" > "$ROOT/.build/py_pgmetrics.json" 2>"$ROOT/.build/py_pgmetrics.err" \
  && pass "python-probe pg-metrics-check ran" || fail "python-probe pg-metrics-check crashed: $(cat "$ROOT/.build/py_pgmetrics.err")"
python3 "$ROOT/compare.py" pgmetrics "$ROOT/.build/go_pgmetrics.json" "$ROOT/.build/py_pgmetrics.json" \
  && pass "pg-metrics-check: identical platform_db_* registry and registered families (names, types, help, labels, buckets)" \
  || fail "pg-metrics-check: platform_db_* metric contracts differ"

# --- pair 3: envelope-check, hmac-check, hmac bidirectional, metrics-check ---
echo
echo "== pair 3: envelope-check =="
"$GO_PROBE_BIN" envelope-check "$FIXTURES/envelope_golden.json" > "$ROOT/.build/go_env.json" 2>&1 \
  && pass "go-probe envelope-check ran" || fail "go-probe envelope-check crashed"
"${PY_RUN[@]}" envelope-check "$FIXTURES/envelope_golden.json" > "$ROOT/.build/py_env.json" 2>&1 \
  && pass "python-probe envelope-check ran" || fail "python-probe envelope-check crashed"
python3 "$ROOT/compare.py" envelope "$ROOT/.build/go_env.json" "$ROOT/.build/py_env.json" \
  && pass "envelope-check: Go and Python parse identically" \
  || fail "envelope-check: Go/Python parse differently"

echo
echo "== pair 3: hmac-check (Go signs fixture, Python verifies + reproduces) =="
"$GO_PROBE_BIN" hmac-check "$FIXTURES/hmac_vector.json" > "$ROOT/.build/go_hmac.json" 2>&1
"${PY_RUN[@]}" hmac-check "$FIXTURES/hmac_vector.json" > "$ROOT/.build/py_hmac.json" 2>&1
python3 -c "
import json,sys
go = json.load(open('$ROOT/.build/go_hmac.json'))
py = json.load(open('$ROOT/.build/py_hmac.json'))
sys.exit(0 if go['all_match'] and py['all_match'] else 1)
" && pass "hmac-check: both languages confirm the fixture's Go-computed signature" \
  || fail "hmac-check: fixture signature check failed"

echo
echo "== pair 3: hmac bidirectional (Python signs, Go verifies) =="
"${PY_RUN[@]}" hmac-sign "$FIXTURES/envelope_golden.json" "$(python3 -c "import json;print(json.load(open('$FIXTURES/hmac_vector.json'))['key_hex'])")" \
  > "$ROOT/.build/py_signed.json" 2>&1
"$GO_PROBE_BIN" hmac-verify < "$ROOT/.build/py_signed.json" > "$ROOT/.build/go_verified_py_sig.json" 2>&1
python3 -c "
import json,sys
r = json.load(open('$ROOT/.build/go_verified_py_sig.json'))
sys.exit(0 if r.get('verified') else 1)
" && pass "hmac bidirectional: Go verifies a Python-computed signature" \
  || fail "hmac bidirectional: Go rejected Python's signature"

echo
echo "== pair 3: metrics-check =="
"$GO_PROBE_BIN" metrics-check > "$ROOT/.build/go_metrics.json" 2>&1 && pass "go-probe metrics-check ran" || fail "go-probe metrics-check crashed"
"${PY_RUN[@]}" metrics-check > "$ROOT/.build/py_metrics.json" 2>&1 && pass "python-probe metrics-check ran" || fail "python-probe metrics-check crashed"
python3 "$ROOT/compare.py" metrics "$ROOT/.build/go_metrics.json" "$ROOT/.build/py_metrics.json" \
  && pass "metrics-check: identical metric name sets" \
  || fail "metrics-check: metric name sets differ"

# --- pair 3: events-wire-check (live SNS/SQS through floci) ---
echo
echo "== pair 3: events-wire-check (live SNS/SQS: each language publishes, the other consumes) =="
AWS_ENDPOINT="http://localhost:$AWS_PORT"
export AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_REGION=us-east-1
EVENTS_CASES="$FIXTURES/events_wire_cases.json"
EVENTS_HMAC_KEY="interop-shared-hmac-key-0123456789abcdef"
OUTBOX_DSN="postgres://postgres:postgres@localhost:$PG_PORT/interop?sslmode=disable"
echo -n "waiting for floci..."
for _ in $(seq 1 60); do
  [ "$(docker inspect --format '{{.State.Health.Status}}' "$(cd "$ROOT" && docker compose ps -q floci)" 2>/dev/null)" = healthy ] && break
  echo -n "."
  sleep 1
done
echo " ready"

probe() { # probe <go|py> <subcommand> [args...]
  local lang=$1; shift
  if [ "$lang" = go ]; then "$GO_PROBE_BIN" "$@"; else "${PY_RUN[@]}" "$@"; fi
}
json_field() { python3 -c "import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$1" "$2"; }
json_len() { python3 -c "import json,sys; print(len(json.load(open(sys.argv[1]))[sys.argv[2]]))" "$1" "$2"; }

# events_scenario <label> <producer> <consumer> <options: comma-separated batch,codec,hmac,fifo>
events_scenario() {
  local label=$1 producer=$2 consumer=$3 options=$4
  local tag="${producer}2${consumer}_$(printf '%s' "$label" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9' '_')"
  local topo="$ROOT/.build/ev_topo_$tag.json" sent="$ROOT/.build/ev_sent_$tag.json" got="$ROOT/.build/ev_got_$tag.json"
  local topo_args=() pub_args=() cons_args=()
  case ",$options," in *,fifo,*) topo_args+=(--fifo); pub_args+=(--fifo) ;; esac
  case ",$options," in *,batch,*) pub_args+=(--mode batch) ;; esac
  case ",$options," in *,codec,*) pub_args+=(--codec glue); cons_args+=(--codec glue) ;; esac
  case ",$options," in *,hmac,*) pub_args+=(--hmac "$EVENTS_HMAC_KEY"); cons_args+=(--hmac "$EVENTS_HMAC_KEY") ;; esac
  if ! probe py events-topology --endpoint "$AWS_ENDPOINT" --name "ev-$producer-$consumer" ${topo_args[@]+"${topo_args[@]}"} \
      > "$topo" 2>"$topo.err"; then
    fail "events-wire $label ($producer->$consumer): topology setup failed: $(tail -3 "$topo.err")"; return
  fi
  if ! probe "$producer" events-publish --endpoint "$AWS_ENDPOINT" --topic "$(json_field "$topo" topic_arn)" \
      --cases "$EVENTS_CASES" ${pub_args[@]+"${pub_args[@]}"} > "$sent" 2>"$sent.err"; then
    fail "events-wire $label ($producer->$consumer): $producer publish crashed: $(tail -3 "$sent.err")"; return
  fi
  if ! probe "$consumer" events-consume --endpoint "$AWS_ENDPOINT" --queue "$(json_field "$topo" queue_url)" \
      --n "$(json_len "$sent" sent)" --timeout 60s ${cons_args[@]+"${cons_args[@]}"} > "$got" 2>"$got.err"; then
    fail "events-wire $label ($producer->$consumer): $consumer consume crashed: $(tail -3 "$got.err")"; return
  fi
  python3 "$ROOT/compare.py" events_wire "$sent" "$got" "$options" \
    && pass "events-wire $label: $producer publishes, $consumer handles every event identically" \
    || fail "events-wire $label ($producer->$consumer): see output above"
}

for direction in "go py" "py go"; do
  set -- $direction
  events_scenario "single publish" "$1" "$2" ""
  events_scenario "HMAC signature attribute" "$1" "$2" "hmac"
  events_scenario "batch publish" "$1" "$2" "batch"
  events_scenario "Glue schema-registry codec" "$1" "$2" "codec"
  events_scenario "FIFO per-group order" "$1" "$2" "fifo"
  events_scenario "FIFO batch with Glue codec" "$1" "$2" "fifo,batch,codec"
done

echo
echo "== pair 3: events-raw-check (hand-crafted SQS bodies: same handle/drop decision) =="
for lang in go py; do
  probe py events-topology --endpoint "$AWS_ENDPOINT" --name "ev-raw-$lang" --queue-only > "$ROOT/.build/ev_raw_q_$lang.json" 2>&1 \
    && probe py events-send-raw --endpoint "$AWS_ENDPOINT" --queue "$(json_field "$ROOT/.build/ev_raw_q_$lang.json" queue_url)" \
         --bodies "$FIXTURES/events_raw_bodies.json" > /dev/null 2>&1 \
    && probe "$lang" events-consume --endpoint "$AWS_ENDPOINT" --queue "$(json_field "$ROOT/.build/ev_raw_q_$lang.json" queue_url)" \
         --n 999 --timeout 15s > "$ROOT/.build/ev_raw_$lang.json" 2>"$ROOT/.build/ev_raw_$lang.err" \
    && pass "events-raw: $lang consumer ran" \
    || fail "events-raw: $lang consumer crashed: $(tail -3 "$ROOT/.build/ev_raw_$lang.err" 2>/dev/null)"
done
python3 "$ROOT/compare.py" events_raw "$ROOT/.build/ev_raw_go.json" "$ROOT/.build/ev_raw_py.json" \
  && pass "events-raw: Go and Python handle or drop every hand-crafted body alike, with the same envelope" \
  || fail "events-raw: Go/Python consumers disagree (see output above)"

echo
echo "== pair 3: events-outbox-check (shared outbox: one language enqueues, the other's runner publishes) =="
for direction in "go py" "py go"; do
  set -- $direction
  enq_lang=$1 run_lang=$2
  topo="$ROOT/.build/ev_ob_topo_$enq_lang.json" enq="$ROOT/.build/ev_ob_enq_$enq_lang.json" got="$ROOT/.build/ev_ob_got_$enq_lang.json"
  if probe py events-topology --endpoint "$AWS_ENDPOINT" --name "ev-outbox-$enq_lang" > "$topo" 2>&1 \
     && probe "$enq_lang" events-outbox-enqueue --dsn "$OUTBOX_DSN" --count 5 > "$enq" 2>"$enq.err" \
     && probe "$run_lang" events-outbox-run --dsn "$OUTBOX_DSN" --endpoint "$AWS_ENDPOINT" --topic "$(json_field "$topo" topic_arn)" --for 5s \
          > /dev/null 2>"$got.err" \
     && probe "$enq_lang" events-consume --endpoint "$AWS_ENDPOINT" --queue "$(json_field "$topo" queue_url)" \
          --n "$(json_len "$enq" ids)" --timeout 30s > "$got" 2>>"$got.err"; then
    python3 "$ROOT/compare.py" events_outbox "$enq" "$got" \
      && pass "events-outbox: $enq_lang enqueues, $run_lang's runner publishes, every event handled (ordered key kept)" \
      || fail "events-outbox ($enq_lang enqueue, $run_lang runner): see output above"
  else
    fail "events-outbox ($enq_lang enqueue, $run_lang runner) crashed: $(tail -3 "$enq.err" "$got.err" 2>/dev/null)"
  fi
done

# --- pairs 2 + 3: the HTTP library and the event library in one process -------
echo
echo "== pairs 2+3: shared-metrics-check =="
if [ "$HAS_SHARED_METRICS" = "1" ]; then
  SHARED_OUT=()
  for order in http-first events-first; do
    "$GO_PROBE_BIN" shared-metrics-check --order "$order" > "$ROOT/.build/go_shared_$order.json" 2>"$ROOT/.build/go_shared_$order.err" \
      && pass "go-probe shared-metrics-check $order ran" || fail "go-probe shared-metrics-check $order crashed (see .build/go_shared_$order.err)"
    "${PY_RUN[@]}" shared-metrics-check --order "$order" > "$ROOT/.build/py_shared_$order.json" 2>"$ROOT/.build/py_shared_$order.err" \
      && pass "python-probe shared-metrics-check $order ran" || fail "python-probe shared-metrics-check $order crashed (see .build/py_shared_$order.err)"
    SHARED_OUT+=("$ROOT/.build/go_shared_$order.json" "$ROOT/.build/py_shared_$order.json")
  done
  python3 "$ROOT/compare.py" shared_metrics "${SHARED_OUT[@]}" \
    && pass "shared metrics: neither library is refused in either start order, one help text" \
    || fail "shared metrics: a library lost platform_dependency_request_seconds"
else
  echo "  SKIP: gincommon, fastapicommon or eventcommon cannot yet share a registered metric"
fi

# --- pair 2: header-check (Python pure-function; no Go equivalent, see README) ---
echo
echo "== pair 2: header-check (python-only pure-function check) =="
"${PY_RUN[@]}" header-check "$FIXTURES/header_cases.json" > "$ROOT/.build/py_header.json" 2>&1
python3 -c "
import json,sys
r = json.load(open('$ROOT/.build/py_header.json'))
sys.exit(0 if r['all_match'] else 1)
" && pass "header-check: fastapicommon.auth.validation matches every fixture case" \
  || fail "header-check: fastapicommon.auth.validation diverges from a fixture case"

# --- pair 2: live cross-service HTTP check ---
echo
echo "== pair 2: live cross-service HTTP check (gincommon server <-> fastapicommon server) =="
# gincommon v1.4.0 requires an observability identity at startup (domain +
# registry environment); v1.3 ignores these, so the probe runs against both.
OBSERVABILITY_DOMAIN=iam ENVIRONMENT=test \
  "$GO_PROBE_BIN" http-serve --port "$GO_HTTP_PORT" --peer "http://localhost:$PY_HTTP_PORT" > "$ROOT/.build/go_server.log" 2>&1 &
GO_SERVER_PID=$!
# fastapicommon likewise requires the observability domain for its platform metrics.
(cd "$PY_PROBE_DIR" && OBSERVABILITY_DOMAIN=iam ENVIRONMENT=test uv run python -m probe http-serve --port "$PY_HTTP_PORT" --peer "http://localhost:$GO_HTTP_PORT") > "$ROOT/.build/py_server.log" 2>&1 &
PY_SERVER_PID=$!

echo -n "waiting for both servers..."
for _ in $(seq 1 30); do
  curl -sf "http://localhost:${GO_HTTP_PORT}/health" >/dev/null 2>&1 && curl -sf "http://localhost:${PY_HTTP_PORT}/health" >/dev/null 2>&1 && break
  echo -n "."
  sleep 1
done
echo " ready"

curl -sf "http://localhost:${GO_HTTP_PORT}/health" >/dev/null 2>&1 && pass "go-probe http-serve /health" || fail "go-probe http-serve /health unreachable"
curl -sf "http://localhost:${PY_HTTP_PORT}/health" >/dev/null 2>&1 && pass "python-probe http-serve /health" || fail "python-probe http-serve /health unreachable"

HEADERS=(-H "x-user-id: u-1" -H "x-tenant-id: acme" -H "x-tenant-roles: admin,operator")
curl -s "${HEADERS[@]}" "http://localhost:${GO_HTTP_PORT}/whoami" > "$ROOT/.build/go_whoami.json" 2>&1
curl -s "${HEADERS[@]}" "http://localhost:${PY_HTTP_PORT}/whoami" > "$ROOT/.build/py_whoami.json" 2>&1
python3 "$ROOT/compare.py" whoami "$ROOT/.build/go_whoami.json" "$ROOT/.build/py_whoami.json" \
  && pass "whoami: identical tenant_id/user_id/roles for the same headers on both servers" \
  || fail "whoami: RequestContext values differ between the two servers"

GO_401=$(curl -s -o "$ROOT/.build/go_401.json" -w "%{http_code}" "http://localhost:${GO_HTTP_PORT}/whoami")
PY_401=$(curl -s -o "$ROOT/.build/py_401.json" -w "%{http_code}" "http://localhost:${PY_HTTP_PORT}/whoami-protected")
GO_401_CT=$(curl -s -o /dev/null -w "%{content_type}" "http://localhost:${GO_HTTP_PORT}/whoami")
PY_401_CT=$(curl -s -o /dev/null -w "%{content_type}" "http://localhost:${PY_HTTP_PORT}/whoami-protected")
python3 "$ROOT/compare.py" error_shape "$ROOT/.build/go_401.json" "$ROOT/.build/py_401.json" "$GO_401" "$PY_401" "$GO_401_CT" "$PY_401_CT" \
  && pass "error shape: both 401s are the same RFC 9457 problem (status=$GO_401/$PY_401)" \
  || fail "error shape: 401 bodies diverge (status=$GO_401/$PY_401)"

# RFC 9457 extension members (gincommon v2.1+ / fastapicommon 0.4+): the same 409 problem, byte
# for byte but the timestamp. One x-request-id for both, so traceId is the same too.
EXT_REQ_ID="interop-problem-extensions"
for lang_port in "go:$GO_HTTP_PORT" "py:$PY_HTTP_PORT"; do
  lang=${lang_port%%:*}
  meta=$(curl -s "${HEADERS[@]}" -H "x-request-id: $EXT_REQ_ID" -o "$ROOT/.build/${lang}_problem_ext.json" \
    -w "%{http_code} %{content_type}" "http://localhost:${lang_port#*:}/problem-extensions")
  printf -v "${lang}_EXT_STATUS" '%s' "${meta%% *}"
  printf -v "${lang}_EXT_CT" '%s' "${meta#* }"
done
python3 "$ROOT/compare.py" problem_extensions "$ROOT/.build/go_problem_ext.json" "$ROOT/.build/py_problem_ext.json" \
  "$go_EXT_STATUS" "$py_EXT_STATUS" "$go_EXT_CT" "$py_EXT_CT" "$EXT_REQ_ID" \
  && pass "problem extensions: both 409s are the same problem bytes, extension members sorted after the standard ones" \
  || fail "problem extensions: the 409 bodies diverge (status=$go_EXT_STATUS/$py_EXT_STATUS)"

# Field-error codes (gincommon / fastapicommon): the same 400 validation-failed problem, a field
# error carrying an optional `code`, byte for byte but the timestamp.
FC_REQ_ID="interop-problem-field-codes"
for lang_port in "go:$GO_HTTP_PORT" "py:$PY_HTTP_PORT"; do
  lang=${lang_port%%:*}
  meta=$(curl -s "${HEADERS[@]}" -H "x-request-id: $FC_REQ_ID" -o "$ROOT/.build/${lang}_problem_fc.json" \
    -w "%{http_code} %{content_type}" "http://localhost:${lang_port#*:}/problem-field-codes")
  printf -v "${lang}_FC_STATUS" '%s' "${meta%% *}"
  printf -v "${lang}_FC_CT" '%s' "${meta#* }"
done
python3 "$ROOT/compare.py" problem_field_codes "$ROOT/.build/go_problem_fc.json" "$ROOT/.build/py_problem_fc.json" \
  "$go_FC_STATUS" "$py_FC_STATUS" "$go_FC_CT" "$py_FC_CT" "$FC_REQ_ID" \
  && pass "problem field codes: both 400s are the same problem bytes, code only on the field error that sets it" \
  || fail "problem field codes: the 400 bodies diverge (status=$go_FC_STATUS/$py_FC_STATUS)"

# Binding errors and `instance` (gincommon v2.13+ / the matching fastapicommon): each case is one
# request sent to both servers, and the two problems must be the same bytes but the timestamp.
# usage: problem_case <name> <status> <member> <expected JSON> <path> [curl args...]
problem_case() {
  local name=$1 status=$2 member=$3 expected=$4 path=$5 lang_port lang meta
  shift 5
  for lang_port in "go:$GO_HTTP_PORT" "py:$PY_HTTP_PORT"; do
    lang=${lang_port%%:*}
    meta=$(curl -s -H "x-request-id: interop-$name" "$@" -o "$ROOT/.build/${lang}_$name.json" \
      -w "%{http_code} %{content_type}" "http://localhost:${lang_port#*:}$path")
    printf -v "${lang}_STATUS" '%s' "${meta%% *}"
    printf -v "${lang}_CT" '%s' "${meta#* }"
  done
  python3 "$ROOT/compare.py" problem_same "$name" "$ROOT/.build/go_$name.json" "$ROOT/.build/py_$name.json" \
    "$go_STATUS" "$py_STATUS" "$go_CT" "$py_CT" "$status" "$member" "$expected" \
    && pass "$name: both servers send the same problem" \
    || fail "$name: the problems diverge (status=$go_STATUS/$py_STATUS)"
}
if [ "$HAS_BINDING_PARITY" = "1" ]; then
  JSON=(-H "Content-Type: application/json")
  LONG=$(printf 'k%.0s' $(seq 1 80))
  CUT=${LONG:0:64}
  problem_case body-not-object 400 detail '"The request body must be an object."' /problem-binding "${HEADERS[@]}" "${JSON[@]}" -d '[]'
  problem_case long-field-name 400 validationErrors "[{\"field\":\"$CUT\",\"message\":\"is not a known field\"}]" \
    /problem-binding "${HEADERS[@]}" "${JSON[@]}" -d "{\"$LONG\":1}"
  # No identity headers: fastapicommon adds tenantId to a 404 that carries them, Gin's 404 runs no auth.
  problem_case escaped-instance 404 instance '"/no-such/a%2Fb%20c"' '/no-such/a%2Fb%20c'
else
  echo "  SKIP: binding errors and instance: gincommon or fastapicommon does not have the change yet"
fi

curl -s "${HEADERS[@]}" "http://localhost:${GO_HTTP_PORT}/call-other" > "$ROOT/.build/go_call_other.json" 2>&1
curl -s "${HEADERS[@]}" "http://localhost:${PY_HTTP_PORT}/call-other" > "$ROOT/.build/py_call_other.json" 2>&1
python3 "$ROOT/compare.py" trace_continuity "$ROOT/.build/go_call_other.json" "$ROOT/.build/py_call_other.json" \
  && pass "trace continuity: own_trace_id == peer's reported trace_id, both directions" \
  || fail "trace continuity: trace ID did not propagate correctly in one direction"

# --- pair 4: the frontend SDK against both live servers ---
echo "== pair 4: frontend SDK ts-probe (problem-decode, propagation, cross-origin) =="
SDK_DIR="${INTEROP_SDK_DIR:-$ROOT/../react/platform-reactcommon}"
TSX="$SDK_DIR/node_modules/.bin/tsx"
if [ -x "$TSX" ]; then
  "$TSX" "$ROOT/ts-probe/main.ts" --go "http://localhost:$GO_HTTP_PORT" --py "http://localhost:$PY_HTTP_PORT" --sdk "$SDK_DIR" \
    > "$ROOT/.build/ts_probe.json" 2>"$ROOT/.build/ts_probe.err" \
    && pass "ts-probe: the SDK parses both servers' problems identically; propagation and cross-origin rules hold" \
    || fail "ts-probe: a check failed (see .build/ts_probe.json and ts_probe.err)"
else
  fail "ts-probe: no frontend SDK with node_modules at $SDK_DIR (run pnpm install there, or set INTEROP_SDK_DIR)"
fi

# --- pair 5: platform-encryption <-> platform-encryption-py (protocol v1, no OpenBao) ---
# encryption-probe is its own Go module (platform-encryption needs a newer toolchain and
# platform-gincommon/v2). Each probe's output is checked against the frozen golden fixtures of
# the platform-encryption checkout (sealed parts under the fixed data key, pe1 context bytes,
# vault:v<N>: parsing) and, once python-probe has an `encryption-check` subcommand
# (python-probe/probe/encryption.py), against each other.
echo
echo "== pair 5: encryption-check (platform-encryption protocol v1) =="
ENC_DIR="${INTEROP_ENCRYPTION_DIR:-$ROOT/../platform-encryption}"
GOLDEN_DIR="$ENC_DIR/pkg/enctest/golden/v1"
if [ ! -d "$GOLDEN_DIR" ]; then
  echo "  SKIP: no platform-encryption checkout at $ENC_DIR (set INTEROP_ENCRYPTION_DIR)"
else
  ENC_SRC="$ROOT/.build/encryption-probe-src"
  ENC_BIN="$ROOT/.build/encryption-probe"
  rm -rf "$ENC_SRC" && mkdir -p "$ENC_SRC" && cp "$ROOT"/encryption-probe/*.go "$ROOT"/encryption-probe/go.mod "$ENC_SRC"/ \
    || { echo "encryption-probe build failed: cannot copy sources"; exit 1; }
  GINCOMMON_DIR="$(cd "$ROOT/../platform-gincommon" 2>/dev/null && pwd)" \
    || { echo "encryption-probe build failed: sibling checkout ../platform-gincommon not found"; exit 1; }
  ENC_ABS="$(cd "$ENC_DIR" && pwd)"
  perl -pi -e 's#^replace (\S+/platform-encryption) => \S+#replace $1 => '"$ENC_ABS"'#; s#^replace (\S+/platform-gincommon/v2) => \S+#replace $1 => '"$GINCOMMON_DIR"'#' "$ENC_SRC/go.mod"
  # GOTOOLCHAIN=auto: the library's go.mod names a newer toolchain than the one go-probe is built with.
  # No GOSUMDB=off: that also blocks the toolchain download; the org's modules are GOPRIVATE.
  (cd "$ENC_SRC" && GOFLAGS=-mod=mod GOTOOLCHAIN=auto GOPRIVATE="github.com/BCBP-SOLUTIONS-FZC-LLC/*" go build -o "$ENC_BIN" .) \
    && pass "encryption-probe built" || fail "encryption-probe build failed"
  PY_ENC_ARGS=()
  PY_ENC_NOTE=""
  if [ -x "$ENC_BIN" ]; then
    "$ENC_BIN" encryption-check "$GOLDEN_DIR" > "$ROOT/.build/go_encryption.json" 2>"$ROOT/.build/go_encryption.err" \
      && pass "encryption-probe encryption-check ran" \
      || fail "encryption-probe encryption-check crashed: $(cat "$ROOT/.build/go_encryption.err")"
    if [ "$HAVE_ENC_PY" = 1 ] && [ -f "$PY_PROBE_DIR/probe/encryption.py" ]; then
      "${PY_RUN[@]}" encryption-check "$GOLDEN_DIR" > "$ROOT/.build/py_encryption.json" 2>"$ROOT/.build/py_encryption.err" \
        && pass "python-probe encryption-check ran" \
        || fail "python-probe encryption-check crashed: $(cat "$ROOT/.build/py_encryption.err")"
      PY_ENC_ARGS=("$ROOT/.build/py_encryption.json")
      PY_ENC_NOTE=" and the other language"
    else
      echo "  SKIP: no platform-encryption-py installed; only the Go side is checked against the golden fixtures"
    fi
    python3 "$ROOT/compare.py" encryption "$ROOT/.build/go_encryption.json" "$GOLDEN_DIR" ${PY_ENC_ARGS[@]+"${PY_ENC_ARGS[@]}"} \
      && pass "encryption-check: output matches the golden fixtures$PY_ENC_NOTE" \
      || fail "encryption-check: output differs from the golden fixtures or the other language (see output above)"

    # --- pair 5: reader-check (truncation.json mutations through each Reader, R1-R3) ---
    "$ENC_BIN" reader-check "$GOLDEN_DIR" > "$ROOT/.build/go_reader.json" 2>"$ROOT/.build/go_reader.err" \
      && pass "encryption-probe reader-check ran" \
      || fail "encryption-probe reader-check crashed: $(cat "$ROOT/.build/go_reader.err")"
    PY_RDR_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" reader-check "$GOLDEN_DIR" > "$ROOT/.build/py_reader.json" 2>"$ROOT/.build/py_reader.err" \
        && pass "python-probe reader-check ran" \
        || fail "python-probe reader-check crashed: $(cat "$ROOT/.build/py_reader.err")"
      PY_RDR_ARGS=("$ROOT/.build/py_reader.json")
    fi
    python3 "$ROOT/compare.py" reader "$ROOT/.build/go_reader.json" "$GOLDEN_DIR" ${PY_RDR_ARGS[@]+"${PY_RDR_ARGS[@]}"} \
      && pass "reader-check: every truncation vector ends as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "reader-check: a truncation vector differs from the fixture or the other language (see output above)"

    # --- pair 5: classify-check (every recorded OpenBao decrypt answer, classified by both libraries) ---
    OBSERVED_ERRORS="$ENC_DIR/internal/core/classify/testdata/openbao_openbao_2.7.3-errors.json"
    if [ -f "$OBSERVED_ERRORS" ]; then
      "$ENC_BIN" classify-check "$OBSERVED_ERRORS" > "$ROOT/.build/go_classify.json" 2>"$ROOT/.build/go_classify.err" \
        && pass "encryption-probe classify-check ran" \
        || fail "encryption-probe classify-check crashed: $(cat "$ROOT/.build/go_classify.err")"
      PY_CLS_ARGS=()
      if [ "$HAVE_ENC_PY" = 1 ]; then
        "${PY_RUN[@]}" classify-check "$OBSERVED_ERRORS" > "$ROOT/.build/py_classify.json" 2>"$ROOT/.build/py_classify.err" \
          && pass "python-probe classify-check ran" \
          || fail "python-probe classify-check crashed: $(cat "$ROOT/.build/py_classify.err")"
        PY_CLS_ARGS=("$ROOT/.build/py_classify.json")
      fi
      python3 "$ROOT/compare.py" classify "$ROOT/.build/go_classify.json" ${PY_CLS_ARGS[@]+"${PY_CLS_ARGS[@]}"} \
        && pass "classify-check: recorded OpenBao answers classified${PY_ENC_NOTE:+ identically in both languages}; LLD-GAP 49 answers are tampered" \
        || fail "classify-check: a recorded answer is classified differently (see output above)"
    else
      echo "  SKIP: $OBSERVED_ERRORS not found (an older platform-encryption checkout)"
    fi

    # --- pair 5: enc-metrics-check (platform_encryption_* contract, no OpenBao) ---
    # Each library registers its collectors against the registry its gincommon / fastapicommon
    # carries; the two registries must agree entry for entry and neither may warn.
    echo
    echo "== pair 5: enc-metrics-check (platform_encryption_* registry contract) =="
    "$ENC_BIN" enc-metrics-check > "$ROOT/.build/go_encmetrics.json" 2>"$ROOT/.build/go_encmetrics.err" \
      && pass "encryption-probe enc-metrics-check ran" \
      || fail "encryption-probe enc-metrics-check crashed: $(cat "$ROOT/.build/go_encmetrics.err")"
    PY_ENCM_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" enc-metrics-check > "$ROOT/.build/py_encmetrics.json" 2>"$ROOT/.build/py_encmetrics.err" \
        && pass "python-probe enc-metrics-check ran" \
        || fail "python-probe enc-metrics-check crashed: $(cat "$ROOT/.build/py_encmetrics.err")"
      PY_ENCM_ARGS=("$ROOT/.build/py_encmetrics.json")
      ENCM_NOTE="identical, "
    else
      echo "  SKIP: no platform-encryption-py; only the Go side's platform_encryption_* contract is checked"
      ENCM_NOTE=""
    fi
    python3 "$ROOT/compare.py" encmetrics "$ROOT/.build/go_encmetrics.json" ${PY_ENCM_ARGS[@]+"${PY_ENCM_ARGS[@]}"} \
      && pass "enc-metrics-check: ${ENCM_NOTE}approved platform_encryption_* registry entries; no registration warnings" \
      || fail "enc-metrics-check: platform_encryption_* contracts differ (see output above)"

    # --- pair 5: config-check, keys-check, limits-check, wire-check (no OpenBao) ---
    # Each fixture is hand-authored from the LLD, not generated from either library: both languages must
    # give the fixture's answer (so neither can drift while the other follows) and agree with each other.
    echo
    echo "== pair 5: config / keys / limits / wire =="
    CFG_CASES="$ROOT/fixtures/encryption_config_cases.json"
    KEYS_CASES="$ROOT/fixtures/encryption_keys_cases.json"
    LIMITS_CASES="$ROOT/fixtures/encryption_limits_cases.json"
    WIRE_CASES="$ROOT/fixtures/encryption_wire_cases.json"
    NESTING_CASES="$ROOT/fixtures/encryption_nesting_cases.json"

    # config-check: the LLD section 12 environment variables (pkg/config.FromLookup, config.from_lookup)
    "$ENC_BIN" config-check "$CFG_CASES" > "$ROOT/.build/go_config.json" 2>"$ROOT/.build/go_config.err" \
      && pass "encryption-probe config-check ran" \
      || fail "encryption-probe config-check crashed: $(cat "$ROOT/.build/go_config.err")"
    PY_CFG_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" config-check "$CFG_CASES" > "$ROOT/.build/py_config.json" 2>"$ROOT/.build/py_config.err" \
        && pass "python-probe config-check ran" \
        || fail "python-probe config-check crashed: $(cat "$ROOT/.build/py_config.err")"
      PY_CFG_ARGS=("$ROOT/.build/py_config.json")
    fi
    python3 "$ROOT/compare.py" config "$ROOT/.build/go_config.json" "$CFG_CASES" ${PY_CFG_ARGS[@]+"${PY_CFG_ARGS[@]}"} \
      && pass "config-check: every environment case read as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "config-check: an environment case differs from the fixture or the other language (see output above)"

    # keys-check: key templates, template sets, key names, purpose selection (golden purposes.json + cases)
    "$ENC_BIN" keys-check "$GOLDEN_DIR" "$KEYS_CASES" > "$ROOT/.build/go_keys.json" 2>"$ROOT/.build/go_keys.err" \
      && pass "encryption-probe keys-check ran" \
      || fail "encryption-probe keys-check crashed: $(cat "$ROOT/.build/go_keys.err")"
    PY_KEYS_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" keys-check "$GOLDEN_DIR" "$KEYS_CASES" > "$ROOT/.build/py_keys.json" 2>"$ROOT/.build/py_keys.err" \
        && pass "python-probe keys-check ran" \
        || fail "python-probe keys-check crashed: $(cat "$ROOT/.build/py_keys.err")"
      PY_KEYS_ARGS=("$ROOT/.build/py_keys.json")
    fi
    python3 "$ROOT/compare.py" keys "$ROOT/.build/go_keys.json" "$GOLDEN_DIR" "$KEYS_CASES" ${PY_KEYS_ARGS[@]+"${PY_KEYS_ARGS[@]}"} \
      && pass "keys-check: templates, template sets, key names and purpose selection as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "keys-check: a template, set, key name or purpose case differs (see output above)"

    # limits-check: format constants, Reader construction rules, SealPart/OpenPart bounds, W3
    "$ENC_BIN" limits-check "$GOLDEN_DIR" "$LIMITS_CASES" > "$ROOT/.build/go_limits.json" 2>"$ROOT/.build/go_limits.err" \
      && pass "encryption-probe limits-check ran" \
      || fail "encryption-probe limits-check crashed: $(cat "$ROOT/.build/go_limits.err")"
    PY_LIM_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" limits-check "$GOLDEN_DIR" "$LIMITS_CASES" > "$ROOT/.build/py_limits.json" 2>"$ROOT/.build/py_limits.err" \
        && pass "python-probe limits-check ran" \
        || fail "python-probe limits-check crashed: $(cat "$ROOT/.build/py_limits.err")"
      PY_LIM_ARGS=("$ROOT/.build/py_limits.json")
    fi
    python3 "$ROOT/compare.py" limits "$ROOT/.build/go_limits.json" "$LIMITS_CASES" ${PY_LIM_ARGS[@]+"${PY_LIM_ARGS[@]}"} \
      && pass "limits-check: constants, Reader bounds and SealPart/OpenPart bounds as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "limits-check: a limit differs from the fixture or the other language (see output above)"

    # wire-check: the decrypt requests each client sends to a real local HTTP server, and how it
    # treats scripted answers (retries, redirects, a 403, malformed tokens, mixed batches)
    "$ENC_BIN" wire-check "$WIRE_CASES" > "$ROOT/.build/go_wire.json" 2>"$ROOT/.build/go_wire.err" \
      && pass "encryption-probe wire-check ran" \
      || fail "encryption-probe wire-check crashed: $(cat "$ROOT/.build/go_wire.err")"
    PY_WIRE_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" wire-check "$WIRE_CASES" > "$ROOT/.build/py_wire.json" 2>"$ROOT/.build/py_wire.err" \
        && pass "python-probe wire-check ran" \
        || fail "python-probe wire-check crashed: $(cat "$ROOT/.build/py_wire.err")"
      PY_WIRE_ARGS=("$ROOT/.build/py_wire.json")
    fi
    python3 "$ROOT/compare.py" wire "$ROOT/.build/go_wire.json" "$WIRE_CASES" ${PY_WIRE_ARGS[@]+"${PY_WIRE_ARGS[@]}"} \
      && pass "wire-check: requests, retries, redirects and answers as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "wire-check: a request or an outcome differs from the fixture or the other language (see output above)"

    # wire-check again, with python-probe driving transit.AsyncClient (PROBE_PYTHON_ASYNC=1): the same fixture, the same Go output
    if [ "$HAVE_ENC_PY" = 1 ]; then
      PROBE_PYTHON_ASYNC=1 "${PY_RUN[@]}" wire-check "$WIRE_CASES" > "$ROOT/.build/py_wire_async.json" 2>"$ROOT/.build/py_wire_async.err" \
        && pass "python-probe wire-check (async client) ran" \
        || fail "python-probe wire-check (async client) crashed: $(cat "$ROOT/.build/py_wire_async.err")"
      python3 "$ROOT/compare.py" wire "$ROOT/.build/go_wire.json" "$WIRE_CASES" "$ROOT/.build/py_wire_async.json" \
        && pass "wire-check: the async client sends the same requests and reaches the same outcomes" \
        || fail "wire-check: the async client differs from the fixture or the other language (see output above)"
    fi

    # nesting-check: a real unwrap and a real decrypt_batch; the metrics count each public call once
    "$ENC_BIN" nesting-check "$NESTING_CASES" > "$ROOT/.build/go_nesting.json" 2>"$ROOT/.build/go_nesting.err" \
      && pass "encryption-probe nesting-check ran" \
      || fail "encryption-probe nesting-check crashed: $(cat "$ROOT/.build/go_nesting.err")"
    PY_NEST_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" nesting-check "$NESTING_CASES" > "$ROOT/.build/py_nesting.json" 2>"$ROOT/.build/py_nesting.err" \
        && pass "python-probe nesting-check ran" \
        || fail "python-probe nesting-check crashed: $(cat "$ROOT/.build/py_nesting.err")"
      PY_NEST_ARGS=("$ROOT/.build/py_nesting.json")
    fi
    python3 "$ROOT/compare.py" nesting "$ROOT/.build/go_nesting.json" "$NESTING_CASES" ${PY_NEST_ARGS[@]+"${PY_NEST_ARGS[@]}"} \
      && pass "nesting-check: an unwrap is one operation, its inner decrypt_batch is not counted${PY_ENC_NOTE:+ in both languages}" \
      || fail "nesting-check: the operation or duration series differ from the fixture or the other language (see output above)"

    # write-check: the stored lookup-hash form (keys.StoredHMAC / HMACVersion; no OpenBao)
    WRITE_CASES="$ROOT/fixtures/encryption_write_cases.json"
    "$ENC_BIN" write-check "$WRITE_CASES" > "$ROOT/.build/go_write.json" 2>"$ROOT/.build/go_write.err" \
      && pass "encryption-probe write-check ran" \
      || fail "encryption-probe write-check crashed: $(cat "$ROOT/.build/go_write.err")"
    PY_WRITE_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" write-check "$WRITE_CASES" > "$ROOT/.build/py_write.json" 2>"$ROOT/.build/py_write.err" \
        && pass "python-probe write-check ran" \
        || fail "python-probe write-check crashed: $(cat "$ROOT/.build/py_write.err")"
      PY_WRITE_ARGS=("$ROOT/.build/py_write.json")
    fi
    python3 "$ROOT/compare.py" write "$ROOT/.build/go_write.json" "$WRITE_CASES" ${PY_WRITE_ARGS[@]+"${PY_WRITE_ARGS[@]}"} \
      && pass "write-check: stored lookup-hash form and version as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "write-check: a stored-form or version case differs from the fixture or the other language (see output above)"

    # write-wire-check: the write side's requests over the wire (encrypt, datakey/wrapped, hmac, key read) against a scripted local server
    WRITE_WIRE_CHECK_CASES="$ROOT/fixtures/encryption_write_wire_cases.json"
    "$ENC_BIN" write-wire-check "$WRITE_WIRE_CHECK_CASES" > "$ROOT/.build/go_write_wire_check.json" 2>"$ROOT/.build/go_write_wire_check.err" \
      && pass "encryption-probe write-wire-check ran" \
      || fail "encryption-probe write-wire-check crashed: $(cat "$ROOT/.build/go_write_wire_check.err")"
    PY_WRITE_WIRE_CHECK_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" write-wire-check "$WRITE_WIRE_CHECK_CASES" > "$ROOT/.build/py_write_wire_check.json" 2>"$ROOT/.build/py_write_wire_check.err" \
        && pass "python-probe write-wire-check ran" \
        || fail "python-probe write-wire-check crashed: $(cat "$ROOT/.build/py_write_wire_check.err")"
      PY_WRITE_WIRE_CHECK_ARGS=("$ROOT/.build/py_write_wire_check.json")
    fi
    python3 "$ROOT/compare.py" write-wire "$ROOT/.build/go_write_wire_check.json" "$WRITE_WIRE_CHECK_CASES" ${PY_WRITE_WIRE_CHECK_ARGS[@]+"${PY_WRITE_WIRE_CHECK_ARGS[@]}"} \
      && pass "write-wire-check: encrypt, wrapped data key, hmac and key-read requests and results as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "write-wire-check: a request or result differs from the fixture or the other language (see output above)"

    # write-wire-check again, with python-probe driving transit.AsyncClient (PROBE_PYTHON_ASYNC=1): the same fixture, the same Go output
    if [ "$HAVE_ENC_PY" = 1 ]; then
      PROBE_PYTHON_ASYNC=1 "${PY_RUN[@]}" write-wire-check "$WRITE_WIRE_CHECK_CASES" > "$ROOT/.build/py_write_wire_async.json" 2>"$ROOT/.build/py_write_wire_async.err" \
        && pass "python-probe write-wire-check (async client) ran" \
        || fail "python-probe write-wire-check (async client) crashed: $(cat "$ROOT/.build/py_write_wire_async.err")"
      python3 "$ROOT/compare.py" write-wire "$ROOT/.build/go_write_wire_check.json" "$WRITE_WIRE_CHECK_CASES" "$ROOT/.build/py_write_wire_async.json" \
        && pass "write-wire-check: the async client sends the same requests and reaches the same outcomes" \
        || fail "write-wire-check: the async client differs from the fixture or the other language (see output above)"
    fi

    # erasure-wire-check: the Destroyer's requests over the wire (key read, deletion_allowed config, delete) against a scripted local server
    ERASURE_WIRE_CASES="$ROOT/fixtures/encryption_erasure_wire_cases.json"
    "$ENC_BIN" erasure-wire-check "$ERASURE_WIRE_CASES" > "$ROOT/.build/go_erasure_wire_check.json" 2>"$ROOT/.build/go_erasure_wire_check.err" \
      && pass "encryption-probe erasure-wire-check ran" \
      || fail "encryption-probe erasure-wire-check crashed: $(cat "$ROOT/.build/go_erasure_wire_check.err")"
    PY_ERASURE_WIRE_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" erasure-wire-check "$ERASURE_WIRE_CASES" > "$ROOT/.build/py_erasure_wire_check.json" 2>"$ROOT/.build/py_erasure_wire_check.err" \
        && pass "python-probe erasure-wire-check ran" \
        || fail "python-probe erasure-wire-check crashed: $(cat "$ROOT/.build/py_erasure_wire_check.err")"
      PY_ERASURE_WIRE_ARGS=("$ROOT/.build/py_erasure_wire_check.json")
    fi
    python3 "$ROOT/compare.py" erasure-wire "$ROOT/.build/go_erasure_wire_check.json" "$ERASURE_WIRE_CASES" ${PY_ERASURE_WIRE_ARGS[@]+"${PY_ERASURE_WIRE_ARGS[@]}"} \
      && pass "erasure-wire-check: destroy, reapply and exists requests and outcomes as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "erasure-wire-check: a request or outcome differs from the fixture or the other language (see output above)"

    # probe-check: the startup probe's reports and requests (DecryptOnly and RoundTrip) against a scripted local server
    PROBE_CASES="$ROOT/fixtures/encryption_probe_cases.json"
    "$ENC_BIN" probe-check "$PROBE_CASES" > "$ROOT/.build/go_probe_check.json" 2>"$ROOT/.build/go_probe_check.err" \
      && pass "encryption-probe probe-check ran" \
      || fail "encryption-probe probe-check crashed: $(cat "$ROOT/.build/go_probe_check.err")"
    PY_PROBE_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" probe-check "$PROBE_CASES" > "$ROOT/.build/py_probe_check.json" 2>"$ROOT/.build/py_probe_check.err" \
        && pass "python-probe probe-check ran" \
        || fail "python-probe probe-check crashed: $(cat "$ROOT/.build/py_probe_check.err")"
      PY_PROBE_ARGS=("$ROOT/.build/py_probe_check.json")
    fi
    python3 "$ROOT/compare.py" probe "$ROOT/.build/go_probe_check.json" "$PROBE_CASES" ${PY_PROBE_ARGS[@]+"${PY_PROBE_ARGS[@]}"} \
      && pass "probe-check: check names, results, reasons and requests as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "probe-check: a report or request differs from the fixture or the other language (see output above)"

    # probe-check again, with python-probe driving transit.AsyncClient and aprobe (PROBE_PYTHON_ASYNC=1)
    if [ "$HAVE_ENC_PY" = 1 ]; then
      PROBE_PYTHON_ASYNC=1 "${PY_RUN[@]}" probe-check "$PROBE_CASES" > "$ROOT/.build/py_probe_async.json" 2>"$ROOT/.build/py_probe_async.err" \
        && pass "python-probe probe-check (async client) ran" \
        || fail "python-probe probe-check (async client) crashed: $(cat "$ROOT/.build/py_probe_async.err")"
      python3 "$ROOT/compare.py" probe "$ROOT/.build/go_probe_check.json" "$PROBE_CASES" "$ROOT/.build/py_probe_async.json" \
        && pass "probe-check: aprobe on the async client reports the same checks and sends the same requests" \
        || fail "probe-check: aprobe differs from the fixture or the other language (see output above)"
    fi

    # env-check: the 'unknown is not local' rule (environment resolution and the local-only settings)
    ENV_CHECK_CASES="$ROOT/fixtures/encryption_env_cases.json"
    "$ENC_BIN" env-check "$ENV_CHECK_CASES" > "$ROOT/.build/go_env_check.json" 2>"$ROOT/.build/go_env_check.err" \
      && pass "encryption-probe env-check ran" \
      || fail "encryption-probe env-check crashed: $(cat "$ROOT/.build/go_env_check.err")"
    PY_ENV_CHECK_ARGS=()
    if [ "$HAVE_ENC_PY" = 1 ]; then
      "${PY_RUN[@]}" env-check "$ENV_CHECK_CASES" > "$ROOT/.build/py_env_check.json" 2>"$ROOT/.build/py_env_check.err" \
        && pass "python-probe env-check ran" \
        || fail "python-probe env-check crashed: $(cat "$ROOT/.build/py_env_check.err")"
      PY_ENV_CHECK_ARGS=("$ROOT/.build/py_env_check.json")
    fi
    python3 "$ROOT/compare.py" env "$ROOT/.build/go_env_check.json" "$ENV_CHECK_CASES" ${PY_ENV_CHECK_ARGS[@]+"${PY_ENV_CHECK_ARGS[@]}"} \
      && pass "env-check: environment resolution and the local-only refusals as the fixture says${PY_ENC_NOTE:+ in both languages}" \
      || fail "env-check: an environment case differs from the fixture or the other language (see output above)"

    # env-check again, with python-probe driving transit.AsyncClient (PROBE_PYTHON_ASYNC=1): the same fixture, the same Go output
    if [ "$HAVE_ENC_PY" = 1 ]; then
      PROBE_PYTHON_ASYNC=1 "${PY_RUN[@]}" env-check "$ENV_CHECK_CASES" > "$ROOT/.build/py_env_async.json" 2>"$ROOT/.build/py_env_async.err" \
        && pass "python-probe env-check (async client) ran" \
        || fail "python-probe env-check (async client) crashed: $(cat "$ROOT/.build/py_env_async.err")"
      python3 "$ROOT/compare.py" env "$ROOT/.build/go_env_check.json" "$ENV_CHECK_CASES" "$ROOT/.build/py_env_async.json" \
        && pass "env-check: the async client sends the same requests and reaches the same outcomes" \
        || fail "env-check: the async client differs from the fixture or the other language (see output above)"
    fi
  fi
fi

kill_tree "$GO_SERVER_PID"
kill_tree "$PY_SERVER_PID"
GO_SERVER_PID=""
PY_SERVER_PID=""

echo
echo "================================================================"
echo "  $PASS passed, $FAIL failed"
echo "================================================================"
if [ "$FAIL" -gt 0 ]; then
  echo "Failures:"
  printf '  - %s\n' "${FAILURES[@]}"
  exit 1
fi
exit 0
