// ts-probe: pair 4 of the harness, the frontend SDK (@platform/frontend-sdk, platform-reactcommon)
// against the live go-probe and python-probe http-serve servers. It runs the SDK's own /http and
// /problem code (from the sibling checkout, under Node's undici fetch) and checks:
//   problem-decode  every error scenario, from both servers, parses into the same ProblemDetails
//                   (instance, traceId and timestamp may differ), never synthetic
//   propagation     the server received the SDK's traceparent and x-request-id; its X-Trace-ID
//                   echo is the trace the SDK sent; no identity header arrived, even when set
//   cross-origin    an allowlisted origin gets correlation but no token; any other origin gets
//                   no traceparent, x-request-id, x-session-id or Authorization
//   stream          ApiClient.stream against fastapicommon's StreamingResponse (Retrieval & Generation's
//                   wire format): frames as written, comments skipped, an error frame, a refusal, abort
// Prints one JSON report and exits 1 when a check fails.
//
//   tsx ts-probe/main.ts --go http://localhost:18081 --py http://localhost:18082 [--sdk <platform-reactcommon>]
import { readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const { values } = parseArgs({
  options: { go: { type: 'string' }, py: { type: 'string' }, sdk: { type: 'string' } },
});
const GO = values.go ?? 'http://localhost:18081';
const PY = values.py ?? 'http://localhost:18082';
const SDK = resolve(values.sdk ?? join(dirname(fileURLToPath(import.meta.url)), '../../react/platform-reactcommon'));
const SRC = join(SDK, 'packages/frontend-sdk/src');

// The SDK's build-time constant, set before any SDK module loads.
(globalThis as { __SDK_VERSION__?: string }).__SDK_VERSION__ = (
  JSON.parse(readFileSync(join(SDK, 'packages/frontend-sdk/package.json'), 'utf8')) as { version: string }
).version;
// The "page" is the Go server: same-origin for the SDK.
(globalThis as { location?: URL }).location = new URL(`${GO}/`);

const core = await import(join(SRC, 'core/index.ts'));
const config = await import(join(SRC, 'config/index.ts'));
const http = await import(join(SRC, 'http/index.ts'));
const problem = await import(join(SRC, 'problem/index.ts'));
const tracing = await import(join(SRC, 'tracing/index.ts'));
const tracingInternals = await import(join(SRC, 'tracing/tracing.ts'));

interface Check {
  name: string;
  pass: boolean;
  detail?: unknown;
}
const checks: Check[] = [];
const check = (name: string, pass: boolean, detail?: unknown) => checks.push({ name, pass, ...(pass ? {} : { detail }) });

// A Go and a Python origin that differ only by host spelling: the allowlist names one exactly.
const PY_ALLOWLISTED = new URL(PY).origin;
const PY_OTHER = PY_ALLOWLISTED.replace('localhost', '127.0.0.1');

core.initializeCore({ serviceName: 'ts-probe', domain: 'iam', environment: 'test', buildVersion: '1.0.0' });
config.setRuntimeConfig(
  config.RuntimeConfigSchema.parse({
    api: { baseUrl: '/', propagationAllowlist: [PY_ALLOWLISTED] },
    telemetry: {},
    auth: { idleTimeoutMs: 1_800_000, redirectPath: '/auth/callback' },
    remotes: { loadTimeoutMs: 10_000, retries: 0 },
    i18n: { defaultLocale: 'en', supportedLocales: ['en'] },
    appUpdate: { pollIntervalMs: 300_000 },
  }),
);
tracingInternals.setTracingInternalsForTests({ exporter: () => ({ export: (_s: unknown, cb: (r: { code: number }) => void) => cb({ code: 0 }), shutdown: async () => {} }) });
tracing.initializeTracing({ otlpBaseUrl: '/otel', sampleRatio: 1, propagationAllowlist: [PY_ALLOWLISTED] });
http.setTokenSource({ getAccessToken: async () => 'probe-token', refresh: async () => false, onUnauthorized: () => {} });

// --- problem-decode -----------------------------------------------------------------------
// [name, path, status, prefix]: the scenarios are mounted under /errors, except the unknown route,
// checked at the server root: under a Starlette mount fastapicommon cannot tell a missing route
// from a missing resource and answers NOT_FOUND instead of ROUTE_NOT_FOUND.
const SCENARIOS: [string, string, number, string?][] = [
  ['validation_failed', '/validation', 400],
  ['unauthorized', '/protected', 401],
  ['not_found', '/tenders/123', 404],
  ['route_not_found', '/no-such-route', 404, ''],
  ['conflict_with_extensions', '/conflict', 409],
  ['about_blank', '/gone', 410],
  ['internal_error', '/internal', 500],
  ['server_timeout', '/slow', 503],
];
const normalise = (p: Record<string, unknown>) => {
  const { type, title, status, detail, errorCode, tenantId, validationErrors, extensions, synthetic, typeId } = p;
  return { type, title, status, detail, errorCode, tenantId, validationErrors, extensions: { ...(extensions as object) }, synthetic, typeId };
};
for (const [name, path, status, prefix = '/errors'] of SCENARIOS) {
  const parsed: Record<string, ReturnType<typeof normalise>> = {};
  for (const [lang, base] of [['go', GO], ['python', PY]] as const) {
    const api = http.createApiClient({ baseUrl: `${base}${prefix}` });
    const err = await api.get(path, { retry: false, auth: false }).then(
      () => undefined,
      (e: unknown) => e,
    );
    if (!problem.isProblemError(err)) {
      check(`problem-decode ${name} (${lang})`, false, { got: String(err) });
      continue;
    }
    parsed[lang] = normalise(err as unknown as Record<string, unknown>);
    check(`problem-decode ${name} (${lang}): status ${status}, parsed, not synthetic`, err.status === status && !err.synthetic, parsed[lang]);
  }
  if (parsed.go && parsed.python) {
    const same = JSON.stringify(parsed.go) === JSON.stringify(parsed.python);
    check(`problem-decode ${name}: Go and Python parse to the same ProblemDetails`, same, parsed);
  }
}

// --- propagation --------------------------------------------------------------------------
interface Echo {
  received_trace_id: string;
  x_request_id: string;
  x_session_id: string;
  authorization: boolean;
  identity_headers: string[];
}
for (const [lang, base] of [['go', GO]] as const) {
  const res = await http.createApiClient({ baseUrl: base }).get('/echo', { headers: { 'X-Tenant-ID': 'other-tenant', 'x-plan': 'enterprise' } });
  const e = res.data as Echo;
  check(`propagation (${lang}): server received the SDK's x-request-id`, e.x_request_id === res.requestId && res.requestId !== '', { e, requestId: res.requestId });
  check(`propagation (${lang}): server joined the SDK's trace (X-Trace-ID = traceparent trace id)`, /^[0-9a-f]{32}$/.test(e.received_trace_id) && res.traceId === e.received_trace_id, { e, traceId: res.traceId });
  check(`propagation (${lang}): x-session-id and the token reach the page origin`, e.x_session_id === core.getSessionId() && e.authorization, e);
  check(`propagation (${lang}): no identity header arrived, though the caller set two`, e.identity_headers.length === 0, e);
}

// --- cross-origin -------------------------------------------------------------------------
{
  const res = await http.createApiClient({ baseUrl: PY_ALLOWLISTED }).get('/echo');
  const e = res.data as Echo;
  check('cross-origin: an allowlisted origin gets traceparent and x-request-id', /^[0-9a-f]{32}$/.test(e.received_trace_id) && e.x_request_id === res.requestId, e);
  check('cross-origin: an allowlisted origin never gets the token', !e.authorization, e);
}
{
  const res = await http.createApiClient({ baseUrl: PY_OTHER }).get('/echo');
  const e = res.data as Echo;
  const clean = e.received_trace_id === '' && e.x_request_id === '' && e.x_session_id === '' && !e.authorization;
  check('cross-origin: any other origin gets no traceparent, x-request-id, x-session-id or Authorization', clean, e);
}

// --- stream (ApiClient.stream against fastapicommon's StreamingResponse) --------------------
// Retrieval & Generation's answer and draft routes are POSTs that answer text/event-stream. python-probe's
// POST /stream writes the same wire format through the real fastapicommon middleware stack (context, timeout,
// metrics, problem handlers). Python only: Go's gincommon has no stream route in this harness.
{
  interface Seen {
    event: string;
    data: unknown;
    at: number;
  }
  const api = http.createApiClient({ baseUrl: PY_ALLOWLISTED });
  const run = async (mode: string, body: unknown = { question: 'q' }, o: Record<string, unknown> = {}) => {
    const started = performance.now();
    const s = await api.stream('POST', '/stream', { query: { mode }, body, ...o });
    const frames: Seen[] = [];
    for await (const f of s) frames.push({ event: f.event, data: JSON.parse(f.data), at: Math.round(performance.now() - started) });
    return { s, frames, ms: Math.round(performance.now() - started) };
  };

  const ok = await run('ok');
  check('stream: the committed status is 200 with text/event-stream', ok.s.status === 200 && /^text\/event-stream/.test(ok.s.headers.get('content-type') ?? ''), { status: ok.s.status, type: ok.s.headers.get('content-type') });
  check('stream: R&G streaming headers pass through (no-cache, X-Accel-Buffering: no)', ok.s.headers.get('cache-control') === 'no-cache' && ok.s.headers.get('x-accel-buffering') === 'no', Object.fromEntries(ok.s.headers));
  check('stream: draft, draft, verdict in order; the heartbeat comment is not delivered', JSON.stringify(ok.frames.map((f) => f.event)) === '["draft","draft","verdict"]', ok.frames);
  check('stream: multi-byte text arrives intact', (ok.frames[1]?.data as { delta?: string } | undefined)?.delta === 'needs a 2.4 m clearance \u2713 \u00e9', ok.frames[1]);
  check('stream: frames arrive as the server writes them, not when the response ends', ok.frames.length === 3 && ok.frames[0]!.at < ok.ms - 500, { frames: ok.frames.map((f) => f.at), ms: ok.ms });
  check("stream: the server echoes the SDK's x-request-id", ok.s.headers.get('x-request-id') === ok.s.requestId && ok.s.requestId !== '', { requestId: ok.s.requestId, echoed: ok.s.headers.get('x-request-id') });

  const echo = (await run('echo', { question: 'q', scope: { tender_id: 't-1' } }, { idempotencyKey: 'intent-123' })).frames[0]!.data as Record<string, unknown>;
  check('stream: accept asks for the event stream, then a problem', echo.accept === 'text/event-stream, application/problem+json', echo);
  check('stream: the JSON body and the Idempotency-Key reach the server', echo.content_type === 'application/json' && echo.idempotency_key === 'intent-123' && JSON.stringify(echo.body) === '{"question":"q","scope":{"tender_id":"t-1"}}', echo);
  check('stream: no token to another origin and no identity header', echo.authorization === false && (echo.identity_headers as string[]).length === 0, echo);
  check('stream: a generated Idempotency-Key is sent for a POST when none is given', /^[0-9a-f-]{36}$/.test(String(((await run('echo')).frames[0]!.data as Record<string, unknown>).idempotency_key)));

  const failed = await run('error');
  const last = failed.frames.at(-1)!;
  const parsed = await problem.parseProblemBody(JSON.stringify(last.data));
  check('stream: a terminal error frame is data, and parseProblemBody reads fastapicommon\'s problem', last.event === 'error' && parsed.status === 503 && parsed.errorCode === 'INFERENCE_UNAVAILABLE' && !parsed.synthetic, { last, status: parsed.status, errorCode: parsed.errorCode });

  const refused = await api.stream('POST', '/stream', { query: { mode: 'refuse' }, body: {} }).then(
    () => undefined,
    (e: unknown) => e,
  );
  check('stream: a refusal before the first byte rejects with fastapicommon\'s ProblemError (409, not synthetic)', problem.isProblemError(refused) && refused.status === 409 && refused.errorCode === 'DRAFT_IN_PROGRESS' && !refused.synthetic, { refused: String(refused) });

  const rejected = async (mode: string) => api.stream('POST', '/stream', { query: { mode }, body: {} }).then(() => undefined, (e: unknown) => e);
  const invalid = await rejected('invalid');
  const fields = problem.isProblemError(invalid) ? invalid.validationErrors : [];
  check('stream: a validation refusal before the first byte (400) carries the field errors and their codes', problem.isProblemError(invalid) && invalid.status === 400 && invalid.errorCode === 'VALIDATION_FAILED' && !invalid.synthetic && fields.length === 2 && fields[0]!.field === 'question' && fields[1]!.code === 'TENDER_REQUIRED', { invalid: String(invalid), fields });
  const rule = await rejected('rule');
  check('stream: a 422 business-rule refusal before the first byte carries its extensions', problem.isProblemError(rule) && rule.status === 422 && rule.errorCode === 'SECTION_LOCKED' && !rule.synthetic && rule.extensions?.locked_by === 'reviewer-1' && rule.extensions?.since_version === 4, { rule: String(rule), extensions: problem.isProblemError(rule) ? rule.extensions : undefined });

  // fastapicommon's TimeoutMiddleware (2 s on this probe): it cancels a handler that has not started its response, and
  // leaves a response that has started alone. Retrieval & Generation's drafts run for minutes, so this is the platform
  // behaviour its streams rely on.
  const long = await run('long');
  check('stream: TimeoutMiddleware does not cut a stream that outlives its timeout (3.5 s against 2 s): every frame and the verdict arrive', long.ms > 3000 && long.frames.length === 8 && long.frames.at(-1)!.event === 'verdict', { ms: long.ms, events: long.frames.map((f) => f.event) });
  const slow = await api.stream('POST', '/stream', { query: { mode: 'slow-start' }, body: {} }).then(
    () => undefined,
    (e: unknown) => e,
  );
  check('stream: a handler slower than the timeout before its first byte is a 503 REQUEST_TIMEOUT problem (not synthetic, no frame)', problem.isProblemError(slow) && slow.status === 503 && slow.errorCode === 'REQUEST_TIMEOUT' && !slow.synthetic, { slow: String(slow) });

  const ac = new AbortController();
  const live = await api.stream('POST', '/stream', { query: { mode: 'ok' }, body: {}, signal: ac.signal });
  let seen = 0;
  for await (const _ of live) {
    seen++;
    ac.abort();
  }
  check('stream: a caller abort mid-stream ends the loop without throwing, after one frame', seen === 1 && ac.signal.aborted, { seen });
}

await tracing.shutdownTracing();
const failed = checks.filter((c) => !c.pass);
console.log(JSON.stringify({ language: 'ts', sdk: (globalThis as { __SDK_VERSION__?: string }).__SDK_VERSION__, all_pass: failed.length === 0, checks }, null, 2));
process.exit(failed.length === 0 ? 0 : 1);
