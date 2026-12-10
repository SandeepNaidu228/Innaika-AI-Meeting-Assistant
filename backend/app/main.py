import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, update

from app.api import build_router
from app.config import get_settings
from app.db import close_db, get_session_factory, init_db
from app.middleware import AuthMiddleware
from app.models import JobRun, JobStatus, Meeting, MeetingStatus
from app.pipeline import start_pipeline_background
from app.scheduler import shutdown_scheduler, start_scheduler
from app.services.chroma import get_chroma
from app.services.embeddings import index_drifted, reindex_ready_meetings
from app.services.job_registry import get_registry, reset_registry
from app.services.storage import get_storage


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in {
                "name", "msg", "args", "levelname", "levelno", "pathname",
                "filename", "module", "exc_info", "exc_text", "stack_info",
                "lineno", "funcName", "created", "msecs", "relativeCreated",
                "thread", "threadName", "processName", "process", "message",
                "taskName",
            }:
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = str(value)
        return json.dumps(payload)


def _configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


_STATUS_CODE_DEFAULTS: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    416: "RANGE_NOT_SATISFIABLE",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_SERVER_ERROR",
}


def _default_code(status_code: int) -> str:
    return _STATUS_CODE_DEFAULTS.get(status_code, f"HTTP_{status_code}")


def _build_error_envelope(detail: Any, status_code: int) -> dict[str, Any]:
    """Normalize an HTTPException detail into the spec-mandated
    `{"code", "message", "details"}` inner envelope."""
    if isinstance(detail, dict) and "code" in detail and "message" in detail:
        envelope: dict[str, Any] = {
            "code": str(detail["code"]),
            "message": str(detail["message"]),
        }
        envelope["details"] = detail.get("details", {})
        return envelope
    if isinstance(detail, dict) and "error" in detail and isinstance(detail["error"], dict):
        # Backward compatibility: detail was wrapped as {"error": {...}}.
        inner = detail["error"]
        envelope = {
            "code": str(inner.get("code", _default_code(status_code))),
            "message": str(inner.get("message", "")),
        }
        envelope["details"] = inner.get("details", {})
        return envelope
    if isinstance(detail, str):
        return {
            "code": _default_code(status_code),
            "message": detail,
            "details": {},
        }
    return {
        "code": _default_code(status_code),
        "message": str(detail),
        "details": {},
    }


def _error_response(status_code: int, detail: Any, headers: dict[str, str] | None = None) -> JSONResponse:
    envelope = _build_error_envelope(detail, status_code)
    response = JSONResponse(
        status_code=status_code,
        content={"error": envelope},
    )
    if headers:
        for key, value in headers.items():
            response.headers[key] = value
    return response


async def _recover_orphaned_meetings() -> None:
    """Recover meetings stuck in PROCESSING after a restart.

    Pipeline tasks are in-process asyncio tasks; if the server stops while a
    pipeline is running (crash, reload, deploy), the meeting row stays
    PROCESSING forever even though nothing is working on it. On startup we:

    1. Flip those rows to FAILED so the dashboard shows the truth.
    2. Fail the in-flight ``JobRun`` rows left behind by the dead task.
    3. When ``AUTO_RESUME_INTERRUPTED_MEETINGS`` is enabled (default) and
       the auto-pipeline is not disabled, automatically re-kick the
       pipeline for each interrupted meeting via :func:`resume_pipeline`.
       Resume skips the expensive transcription/diarization stages when
       their outputs already exist, so a 40-minute meeting interrupted
       mid-processing does NOT need a manual "Reprocess" click — and it
       does not re-transcribe the whole file when the transcript was
       already saved.
    """
    log = logging.getLogger("ama.lifespan")
    try:
        settings = get_settings()
        factory = get_session_factory()
        will_resume = (
            settings.auto_resume_interrupted_meetings
            and not settings.disable_autopipeline
        )
        async with factory() as session:
            # Collect the stuck ids BEFORE the update so we can resume
            # them afterwards.
            interrupted_ids = list(
                (
                    await session.execute(
                        select(Meeting.id).where(
                            Meeting.status == MeetingStatus.PROCESSING
                        )
                    )
                ).scalars().all()
            )
            await session.execute(
                update(Meeting)
                .where(Meeting.status == MeetingStatus.PROCESSING)
                .values(
                    status=MeetingStatus.FAILED,
                    error_message=(
                        "Processing interrupted by server restart; auto-resuming now."
                        if will_resume
                        else "Processing interrupted by server restart; "
                        "click Reprocess to retry."
                    ),
                )
            )
            # Also fail the in-flight job runs left behind by the dead task.
            await session.execute(
                update(JobRun)
                .where(JobRun.status == JobStatus.RUNNING)
                .values(
                    status=JobStatus.FAILED,
                    error_message="Interrupted by server restart",
                )
            )
            await session.commit()
            if interrupted_ids:
                log.info(
                    "startup.recovered_orphaned_meetings",
                    extra={"count": len(interrupted_ids)},
                )

        if (
            interrupted_ids
            and settings.auto_resume_interrupted_meetings
            and not settings.disable_autopipeline
        ):
            for meeting_id in interrupted_ids:
                start_pipeline_background(meeting_id, resume=True)
            log.info(
                "startup.resumed_orphaned_meetings",
                extra={"count": len(interrupted_ids)},
            )
    except Exception as exc:  # noqa: BLE001 - recovery is best-effort
        log.warning(
            "startup.recovery_failed",
            extra={"error": str(exc)},
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _configure_logging()
    log = logging.getLogger("ama.lifespan")
    settings = get_settings()
    log.info("startup", extra={"storage_dir": str(settings.storage_dir)})
    await get_storage().init()
    await init_db()
    # Reset meetings orphaned by a previous shutdown/crash so the dashboard
    # does not show a forever-PROCESSING row.
    await _recover_orphaned_meetings()
    chroma = get_chroma()
    chroma.init()

    # Phase 7 integrity: when the vector store has drifted from the DB
    # (e.g. a collection self-heal wipe left ChromaDB empty while
    # ``EmbeddingChunk`` rows exist — or READY meetings were never
    # indexed), rebuild the index in the background so chat/search never
    # silently return "nothing found" for data that exists. Non-blocking
    # and idempotent (``embed_meeting`` clears + rebuilds per meeting).
    async def _repair_index_if_drifted() -> None:
        try:
            if await index_drifted():
                log.warning("startup.index_repair.start")
                stats = await reindex_ready_meetings()
                log.info("startup.index_repair.done", extra=stats)
        except Exception as exc:  # noqa: BLE001 - repair is best-effort
            log.warning(
                "startup.index_repair.failed", extra={"error": str(exc)}
            )

    repair_task = asyncio.create_task(_repair_index_if_drifted())

    # Touch the registry so it is initialized at startup; reset on shutdown.
    get_registry()
    # Phase 3: start the platform-integration poller.
    start_scheduler()
    log.info("startup.done")
    try:
        yield
    finally:
        # Cancel the index-repair task BEFORE closing the DB engine so a
        # mid-repair embed cannot write to a torn-down connection pool.
        # The task only opens short-lived sessions and catches per-meeting
        # errors, so an interrupted repair degrades gracefully and the
        # next startup re-detects the drift.
        if repair_task and not repair_task.done():
            repair_task.cancel()
            try:
                await asyncio.wait_for(repair_task, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        await shutdown_scheduler()
        reset_registry()
        await close_db()
        log.info("shutdown.done")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="AI Meeting Assistant",
        version="0.1.0",
        description="Meeting documentation with transcription and diarization.",
        lifespan=lifespan,
    )

    # AuthMiddleware is registered BEFORE CORSMiddleware. add_middleware
    # inserts at the front of the stack, so the last-added middleware is the
    # outermost: ordering them this way makes CORS wrap AuthMiddleware, which
    # means CORS still attaches Access-Control-* headers to the 401 responses
    # AuthMiddleware emits for cross-origin clients.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        return _error_response(exc.status_code, exc.detail, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {
                "code": "VALIDATION_ERROR",
                "message": "Request validation failed",
                "details": exc.errors(),
            },
        )

    @app.exception_handler(Exception)
    async def generic_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger = logging.getLogger("ama.error")
        logger.exception(
            "unhandled_exception", extra={"path": request.url.path, "error": str(exc)}
        )
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred",
                "details": {},
            },
        )

    # --- Optional single-container SPA serving -------------------------------
    # When SERVE_STATIC_DIR points at a built React/Vite ``dist/`` directory,
    # the API serves the frontend itself (used by the single Hugging Face
    # Space deployment). When unset/empty (the default), behavior is exactly
    # as before: ``GET /`` returns the JSON metadata response below.
    # Static paths never reach AuthMiddleware's login gate because it only
    # guards paths starting with ``/api/`` (see app/middleware.py).
    if settings.serve_static_dir:
        from fastapi.responses import FileResponse
        from fastapi.staticfiles import StaticFiles

        _static_root = Path(settings.serve_static_dir).resolve()
        _index_html = _static_root / "index.html"

        @app.get("/", include_in_schema=False)
        async def spa_root() -> FileResponse:
            return FileResponse(_index_html)

        # Client-side routing fallback: any non-API GET that didn't match an
        # API route (registered above, so they win) gets the SPA shell.
        @app.get("/{spa_path:path}", include_in_schema=False)
        async def spa_fallback(spa_path: str) -> FileResponse:
            candidate = (_static_root / spa_path).resolve()
            # Guard against path traversal outside dist/.
            if candidate.is_file() and candidate.is_relative_to(_static_root):
                return FileResponse(candidate)
            return FileResponse(_index_html)

    else:

        @app.get("/", tags=["meta"])
        async def root() -> dict[str, str]:
            return {"name": "ai-meeting-assistant", "docs": "/docs"}

    api_router = build_router()
    app.include_router(api_router)

    return app


app = create_app()
