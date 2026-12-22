from __future__ import annotations

import argparse
import asyncio
import json
import os

from fastapi import Depends, FastAPI, Request
from fastapi.responses import StreamingResponse

from fastapicommon.auth import CurrentUser, require_authenticated_user
from fastapicommon.bootstrap import create_platform_app
from fastapicommon.config.settings import PlatformSettings
from fastapicommon.context import get_request_context
from fastapicommon.exceptions import BusinessRuleViolationException, ConflictException, ValidationException
from fastapicommon.problem import TYPE_SERVICE_UNAVAILABLE, FieldError, StrictModel
from fastapicommon.problem.core import build_problem
from fastapicommon.propagation import create_platform_http_client


STREAM_TIMEOUT_SECONDS = 2.0


class BindingBody(StrictModel):
    name: str = ""


def build_app() -> FastAPI:
    # A short request timeout (the default is 30 s) so the stream checks can show, in seconds, what
    # TimeoutMiddleware does to a streaming response; every other route here answers in milliseconds.
    app = create_platform_app(app_name="python-probe", settings=PlatformSettings(request_timeout_seconds=STREAM_TIMEOUT_SECONDS))

    @app.get("/whoami")
    async def whoami() -> dict[str, object]:
        ctx = get_request_context()
        return {
            "language": "python",
            "tenant_id": ctx.tenant_id,
            "user_id": ctx.user_id,
            "roles": list(ctx.roles),
            "trace_id": ctx.trace_id,
            "client_ip": ctx.client_ip,
        }

    @app.get("/whoami-protected")
    async def whoami_protected(
        user: CurrentUser = Depends(require_authenticated_user),
    ) -> dict[str, object]:
        # Go enforces RequireAuth as blanket route-group middleware (see go-probe/httpserve.go);
        # Python's idiomatic equivalent is a per-route dependency (see COMPATIBILITY.md § pair 2,
        # item 8 — a documented, accepted divergence in *mechanism*, not in the validation rule
        # or error shape once either mechanism actually triggers). This route exists solely so
        # run_interop.sh can compare the two languages' 401 error bodies directly.
        ctx = get_request_context()
        return {
            "language": "python",
            "tenant_id": ctx.tenant_id,
            "user_id": user.user_id,
            "roles": list(ctx.roles),
        }

    @app.get("/problem-extensions")
    async def problem_extensions() -> None:
        # The same problem go-probe's /problem-extensions sends (fastapicommon 0.4+): extension
        # members after the standard ones, sorted by name, colliding/invalid names dropped.
        raise (
            ConflictException("The tenant was modified concurrently.", code="VERSION_CONFLICT")
            .with_extension("record_version", 7)
            .with_extensions(
                {
                    "active_workflows": ["wf-1", "wf-2"],
                    "Zeta": True,
                    "status": 200,
                    "traceId": "forged",
                    "TenantID": "other-tenant",
                    "bad-name": 1,
                }
            )
        )

    @app.get("/problem-field-codes")
    async def problem_field_codes() -> None:
        # The same problem go-probe's /problem-field-codes sends: a field error with an optional
        # machine-readable code, sent only when set.
        raise ValidationException(
            validation_errors=[
                FieldError(field="flows[0]", message="is invalid", code="DUPLICATE_SEQUENCE_FLOW"),
                FieldError(field="name", message="is required"),
            ]
        )

    # The same strict body go-probe's /problem-binding binds (fastapicommon, the release after 0.10).
    @app.post("/problem-binding")
    async def problem_binding(body: BindingBody) -> BindingBody:
        return body

    @app.get("/call-other")
    async def call_other() -> dict[str, object]:
        peer = os.environ.get("PROBE_PEER_URL", "")
        if not peer:
            return {"error": "PROBE_PEER_URL not configured"}
        ctx = get_request_context()
        async with create_platform_http_client() as client:
            resp = await client.get(f"{peer}/whoami")
        return {
            "language": "python",
            "own_trace_id": ctx.trace_id,
            "peer_response": resp.json(),
            "peer_status": resp.status_code,
        }

    # For the frontend SDK's ts-probe (pair 4): the problem scenarios of problem-bodies under
    # /errors, and an unprotected /echo reporting the correlation and identity headers received.
    from probe import problem_bodies

    app.mount("/errors", problem_bodies.build_app())

    @app.get("/echo")
    async def echo(request: Request) -> dict[str, object]:
        traceparent = request.headers.get("traceparent", "")
        parts = traceparent.split("-")
        trace_id = parts[1] if len(parts) == 4 and len(parts[1]) == 32 and parts[1] != "0" * 32 else ""
        return {
            "language": "python",
            "traceparent": traceparent,
            "received_trace_id": trace_id,
            "x_request_id": request.headers.get("x-request-id", ""),
            "x_session_id": request.headers.get("x-session-id", ""),
            "authorization": "authorization" in request.headers,
            "identity_headers": [h for h in IDENTITY_HEADERS if h in request.headers],
        }

    # For the frontend SDK's ApiClient.stream (pair 4): a POST that answers text/event-stream the way
    # Retrieval & Generation's answer and draft routes do (named events, a ": heartbeat" comment, a terminal
    # verdict or error frame, Cache-Control: no-cache, X-Accel-Buffering: no), through the real
    # fastapicommon middleware stack. ?mode=ok | error (a terminal error frame carrying a problem body) |
    # refuse (a 409 problem before the first byte) | invalid (a 400 validation problem with field errors) | rule (a 422
    # business-rule problem with extensions, before the first byte) | echo (one verdict frame: what the server received) | long (frames for about 3.5 s, longer than the
    # request timeout: TimeoutMiddleware must not cut a response that has started) | slow-start (the handler
    # takes longer than the timeout before it returns the response: a 503 REQUEST_TIMEOUT problem, no frame).
    @app.post("/stream")
    async def stream(request: Request, mode: str = "ok") -> StreamingResponse:
        body = await request.json()
        if mode == "slow-start":
            await asyncio.sleep(STREAM_TIMEOUT_SECONDS + 1.5)
        if mode == "invalid":
            raise ValidationException(
                validation_errors=[
                    FieldError(field="question", message="must not be empty"),
                    FieldError(field="scope.tender_id", message="is required", code="TENDER_REQUIRED"),
                ]
            )
        if mode == "rule":
            raise BusinessRuleViolationException(
                "The section is locked for review.", code="SECTION_LOCKED"
            ).with_extension("locked_by", "reviewer-1").with_extensions({"since_version": 4})
        if mode == "refuse":
            raise ConflictException("A draft for this section is already being generated.", code="DRAFT_IN_PROGRESS")

        def frame(event: str, data: object) -> bytes:
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()

        async def frames():  # type: ignore[no-untyped-def]
            if mode == "echo":
                yield frame(
                    "verdict",
                    {
                        "accept": request.headers.get("accept", ""),
                        "content_type": request.headers.get("content-type", ""),
                        "idempotency_key": request.headers.get("idempotency-key", ""),
                        "x_request_id": request.headers.get("x-request-id", ""),
                        "authorization": "authorization" in request.headers,
                        "identity_headers": [h for h in IDENTITY_HEADERS if h in request.headers],
                        "body": body,
                    },
                )
                return
            if mode == "long":
                for i in range(7):
                    yield frame("draft", {"delta": f"part {i}", "citation_refs": []})
                    await asyncio.sleep(0.5)
                yield frame("verdict", {"artefact_id": "a-1", "evidence_tier": "FULL"})
                return
            yield frame("draft", {"delta": "The access route specified in clause 3.4.2 ", "citation_refs": ["c-07"]})
            await asyncio.sleep(0.3)
            yield b": heartbeat\n\n"
            await asyncio.sleep(0.3)
            yield frame("draft", {"delta": "needs a 2.4 m clearance \u2713 \u00e9", "citation_refs": []})
            await asyncio.sleep(0.3)
            if mode == "error":
                problem = build_problem(
                    TYPE_SERVICE_UNAVAILABLE, detail="The inference backend is unavailable.", error_code="INFERENCE_UNAVAILABLE"
                )
                yield frame("error", problem)
                return
            yield frame("verdict", {"artefact_id": "a-1", "evidence_tier": "PARTIAL"})

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


# Headers only the gateway may set (gincommon's three plus IAM's ingress strip-list).
IDENTITY_HEADERS = ("x-user-id", "x-tenant-id", "x-tenant-roles", "x-departments", "x-plan", "x-feature-flags", "x-residency-mode", "x-auth-time")


def run(args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="http-serve")
    parser.add_argument("--port", default="8082")
    parser.add_argument("--peer", default="")
    parsed = parser.parse_args(args)

    if parsed.peer:
        os.environ["PROBE_PEER_URL"] = parsed.peer

    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=int(parsed.port), log_level="warning")
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(run(sys.argv[1:]))
