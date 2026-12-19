"""Loopback-only FastAPI controller, static dashboard delivery and bounded errors."""

from __future__ import annotations

import hmac
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from clawback import __version__
from clawback.config import (
    Settings,
    ensure_state_dirs,
    ensure_token_file,
    load_token_if_present,
)
from clawback.contracts import (
    ApiError,
    CreateAttemptRequest,
    CreateChallengeRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    CreateRunRequest,
    FinishRunRequest,
    LiveChallengeRequest,
    error_body,
)
from clawback.live import LiveManager, client_ip_from_request
from clawback.store import Database
from clawback.worker import AttemptExecutor, AttemptWorkerPool

logger = logging.getLogger("clawback.api")

CSP_HEADER = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, int]] = {}

    def check(self, key: str) -> tuple[bool, int]:
        now = self.clock()
        with self._lock:
            start, count = self._buckets.get(key, (now, 0))
            if now - start >= self.window_seconds:
                start, count = now, 0
            count += 1
            self._buckets[key] = (start, count)
            if count > self.limit:
                retry_after = max(1, int(self.window_seconds - (now - start)) + 1)
                return False, retry_after
            return True, 0


def _security_headers(response: Response, is_api: bool) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", CSP_HEADER)
    if is_api:
        response.headers.setdefault("Cache-Control", "no-store")


def _hostname(host_header: str) -> str:
    value = host_header.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.split(":", 1)[0]


def create_app(
    settings: Settings | None = None,
    runtime_factory: Any = None,
    limiter_clock: Callable[[], float] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    database = Database(settings.database_url)
    service = None
    live_service: LiveManager | None = None
    worker_pool_holder: dict[str, AttemptWorkerPool | None] = {"pool": None}
    limiter = RateLimiter(
        settings.rate_limit_requests,
        settings.rate_limit_window_seconds,
        clock=limiter_clock or time.monotonic,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ensure_state_dirs(settings)
        ensure_token_file(settings.token_file)
        nonlocal service
        from clawback.runs import RunService

        service = RunService(settings, database, runtime_factory=runtime_factory)
        app.state.service = service
        executor = AttemptExecutor(settings, database, runtime_factory=runtime_factory)
        pool = AttemptWorkerPool(executor)
        worker_pool_holder["pool"] = pool
        app.state.worker_pool = pool
        try:
            database.migrate()
        except Exception as exc:
            logger.error("Database migration unavailable at startup: %s", type(exc).__name__)
        try:
            if database.ping():
                service.reconcile_on_startup()
                service.expire_old_artifacts()
                service.cleanup_unused_artifacts()
                service.cleanup_challenge_orphans()
                get_live().mark_stale_launches()
        except Exception as exc:
            logger.error("Startup reconciliation failed: %s", type(exc).__name__)
        try:
            yield
        finally:
            if live_service is not None:
                live_service.shutdown()
            pool.shutdown(wait=True)
            worker_pool_holder["pool"] = None

    app = FastAPI(
        title="ClawBack",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.database = database

    def get_service() -> Any:
        if service is None:
            from clawback.runs import RunService

            return RunService(settings, database, runtime_factory=runtime_factory)
        return service

    def get_live() -> LiveManager:
        nonlocal live_service
        if live_service is None:
            live_service = LiveManager(settings, database, lambda: get_service())
        return live_service

    def get_pool() -> AttemptWorkerPool | None:
        return worker_pool_holder["pool"]

    def require_token(request: Request) -> None:
        provided = request.headers.get("x-clawback-token")
        expected = load_token_if_present(settings.token_file)
        if not provided or not expected or not hmac.compare_digest(provided, expected):
            raise ApiError(401, "unauthorized", "A valid private agent token is required for mutations.")

    def reject_query(request: Request, allowed: set[str]) -> None:
        keys = set(request.query_params.keys())
        extras = keys - allowed
        if extras:
            raise ApiError(422, "invalid_query", "Unrecognized query parameters.")
        for key in keys:
            if len(request.query_params.getlist(key)) > 1:
                raise ApiError(422, "invalid_query", "Repeated query parameters are not allowed.")

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Response:
        path = request.url.path
        is_api = path.startswith("/api")
        host_header = request.headers.get("host", "")
        if _hostname(host_header) not in settings.allowed_hostnames:
            response: Response = JSONResponse(
                status_code=403,
                content=error_body("invalid_host", "Host header is not allowed."),
            )
            _security_headers(response, is_api)
            return response
        if is_api:
            origin = request.headers.get("origin")
            if origin is not None and origin not in settings.allowed_origins:
                response = JSONResponse(
                    status_code=403,
                    content=error_body("invalid_origin", "Cross-origin requests are not allowed."),
                )
                _security_headers(response, True)
                return response
            fetch_site = request.headers.get("sec-fetch-site")
            if fetch_site is not None and fetch_site not in ("same-origin", "same-site", "none"):
                response = JSONResponse(
                    status_code=403,
                    content=error_body("invalid_origin", "Cross-site requests are not allowed."),
                )
                _security_headers(response, True)
                return response
            client_key = request.client.host if request.client else "local"
            allowed, retry_after = limiter.check(client_key)
            if not allowed:
                response = JSONResponse(
                    status_code=429,
                    content=error_body("rate_limited", "Too many requests; slow down."),
                    headers={"Retry-After": str(retry_after)},
                )
                _security_headers(response, True)
                return response
        body_limit = 4096 if path == "/api/live-challenges" else 65536
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = 0
            if declared > body_limit:
                response = JSONResponse(
                    status_code=413,
                    content=error_body("payload_too_large", "Request body is too large."),
                )
                _security_headers(response, is_api)
                return response
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            raw_body = await request.body()
            if len(raw_body) > body_limit:
                response = JSONResponse(
                    status_code=413,
                    content=error_body("payload_too_large", "Request body is too large."),
                )
                _security_headers(response, is_api)
                return response
        try:
            response = await call_next(request)
        except ApiError as exc:
            response = JSONResponse(
                status_code=exc.status_code,
                content=error_body(exc.code, exc.message),
                headers=exc.headers,
            )
        _security_headers(response, is_api)
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc.code, exc.message),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {"loc": ("request",), "msg": "Invalid request"}
        location = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = (
            f"{location}: {first.get('msg', 'Invalid request')}"
            if location
            else str(first.get("msg", "Invalid request"))
        )
        return JSONResponse(status_code=422, content=error_body("invalid_request", message[:240]))

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status = int(exc.status_code)
        if status == 404:
            code, message = "not_found", "Resource not found."
        elif status == 405:
            code, message = "method_not_allowed", "Method not allowed."
        else:
            code, message = "http_error", "Request failed."
        return JSONResponse(status_code=status, content=error_body(code, message))

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled controller error: %s", type(exc).__name__)
        return JSONResponse(status_code=500, content=error_body("internal_error", "Internal controller error."))

    # ---------------------------------------------------------------- API routes
    @app.get("/api/health")
    def health() -> JSONResponse:
        payload = get_service().health()
        payload["version"] = __version__
        status_code = 200 if payload.get("database") else 503
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/api/snapshots")
    def snapshots(request: Request) -> JSONResponse:
        reject_query(request, {"scenario"})
        scenario = request.query_params.get("scenario", "standard")
        return JSONResponse(content=get_service().list_snapshots(scenario))

    @app.get("/api/challenges")
    def list_challenges(request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_service().list_challenges())

    @app.post("/api/live-challenges")
    def create_live_challenge(request: Request, body: LiveChallengeRequest) -> JSONResponse:
        reject_query(request, set())
        client_ip = client_ip_from_request(request)
        status_code, payload = get_live().start_live_challenge(body.access_code, client_ip)
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/api/live-challenges/status")
    def live_challenge_status(request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_live().status())

    @app.post("/api/challenges")
    def create_challenge(
        request: Request,
        body: CreateChallengeRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload, _created = get_service().create_challenge(body, actor="operator")
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/api/challenges/{challenge_id}")
    def challenge_detail(challenge_id: UUID, request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_service().get_challenge(challenge_id))

    @app.get("/api/runs")
    def runs(request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_service().list_runs())

    @app.post("/api/runs")
    def create_run(
        request: Request,
        body: CreateRunRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload, _created = get_service().create_run(body, actor="agent")
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: UUID, request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_service().get_run_detail(run_id))

    @app.post("/api/runs/{run_id}/attempts")
    def create_attempt(
        run_id: UUID,
        request: Request,
        body: CreateAttemptRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload, created, attempt_id = get_service().create_attempt(run_id, body, actor="agent")
        if created and attempt_id is not None:
            pool = get_pool()
            if pool is None:
                raise ApiError(503, "worker_unavailable", "Attempt worker is not running.")
            pool.submit(run_id, attempt_id)
        return JSONResponse(status_code=status_code, content=payload)

    @app.post("/api/runs/{run_id}/probes")
    def create_probe(
        run_id: UUID,
        request: Request,
        body: CreateProbeRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload, _created = get_service().create_probe(run_id, body, actor="agent")
        return JSONResponse(status_code=status_code, content=payload)

    @app.post("/api/runs/{run_id}/reconstructions")
    def create_reconstruction(
        run_id: UUID,
        request: Request,
        body: CreateReconstructionRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload, created, attempt_id = get_service().create_reconstruction(
            run_id, body, actor="agent"
        )
        if created and attempt_id is not None:
            pool = get_pool()
            if pool is None:
                raise ApiError(503, "worker_unavailable", "Attempt worker is not running.")
            pool.submit(run_id, attempt_id)
        return JSONResponse(status_code=status_code, content=payload)

    @app.post("/api/runs/{run_id}/finish")
    def finish_run(
        run_id: UUID,
        request: Request,
        body: FinishRunRequest,
        _: None = Depends(require_token),
    ) -> JSONResponse:
        reject_query(request, set())
        status_code, payload = get_service().finish_run(run_id, body, actor="agent")
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/api/runs/{run_id}/report")
    def report(run_id: UUID, request: Request) -> JSONResponse:
        reject_query(request, set())
        return JSONResponse(content=get_service().get_report(run_id))

    @app.get("/api/runs/{run_id}/proof")
    def proof(run_id: UUID, request: Request) -> Response:
        reject_query(request, set())
        proof_row, path = get_service().get_proof(run_id)
        filename = str(proof_row["filename"])
        return FileResponse(
            path=str(path),
            media_type="application/pdf",
            filename=filename,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def api_not_found(rest: str) -> JSONResponse:
        return JSONResponse(status_code=404, content=error_body("not_found", "Resource not found."))

    # ---------------------------------------------------------------- static dashboard
    web_dist = settings.resolved_web_dist
    assets_dir = web_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/")
    def index() -> Response:
        index_path = web_dist / "index.html"
        if not index_path.is_file():
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "code": "dashboard_not_built",
                        "message": "Dashboard is not built. Run make build-web.",
                    }
                },
            )
        return FileResponse(path=str(index_path), media_type="text/html")

    return app
