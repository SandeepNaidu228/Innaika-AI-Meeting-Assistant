"""Phase 3 webhook receivers.

Endpoints
---------
- POST /api/webhooks/zoom
- POST /api/webhooks/teams
- POST /api/webhooks/google_meet

Each endpoint validates the platform's signature/token first. Invalid
→ 401. On a recognised ``recording.completed``-type event the handler
creates a ``Meeting`` row and kicks the pipeline.
"""

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse

from app.services.integrations import google_meet as google_service
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service

logger = logging.getLogger("ama.routes.webhooks")

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


async def _read_body(request: Request) -> bytes:
    return await request.body()


def _bad_signature() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "code": "WEBHOOK_SIGNATURE_INVALID",
            "message": "Webhook signature did not validate",
            "details": {},
        },
    )


def _safe_json(body: bytes) -> dict[str, Any] | None:
    try:
        if isinstance(body, (bytes, bytearray)):
            return json.loads(body.decode("utf-8"))
        return json.loads(str(body))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Zoom
# ---------------------------------------------------------------------------


@router.post("/zoom")
async def zoom_webhook(request: Request) -> dict[str, Any]:
    body = await _read_body(request)
    headers = {k: v for k, v in request.headers.items()}

    if not zoom_service.is_configured() or not zoom_service.verify_webhook_signature(headers, body):
        # Webhook may be received even when not configured; reject
        # with 401. If the secret is unset we always reject.
        raise _bad_signature()

    payload = _safe_json(body) or {}
    event = zoom_service.parse_recorded_event(payload)
    if event is None:
        # Non-recording event: acknowledge so Zoom doesn't retry.
        return {"status": "ignored", "reason": "not a recording.completed event"}

    rec_id = event["recording_id"]
    title = event.get("meeting_title")
    try:
        meeting = await zoom_service.import_recording(rec_id, title, session=None)
    except Exception as exc:  # noqa: BLE001
        logger.exception("zoom.webhook_import_failed", extra={"recording_id": rec_id})
        # Acknowledge so Zoom doesn't retry forever; the failure is
        # visible in the JobRun + meeting.error_message.
        return {
            "status": "error",
            "recording_id": rec_id,
            "error": str(exc),
        }
    return {"status": "imported", "recording_id": rec_id, "meeting_id": meeting.id}


# ---------------------------------------------------------------------------
# Teams (Microsoft Graph subscription notifications)
# ---------------------------------------------------------------------------


@router.post("/teams")
async def teams_webhook(request: Request):
    body = await _read_body(request)
    headers = {k: v for k, v in request.headers.items()}

    # Graph sends a handshake the first time we register a
    # subscription: the body contains a ``validationToken`` and the
    # endpoint must echo it back as text/plain.
    validation_token = teams_service.handle_validation_handshake(body)
    if validation_token is not None:
        return PlainTextResponse(
            content=validation_token,
            media_type="text/plain",
            status_code=200,
        )

    if not teams_service.is_configured() or not teams_service.verify_webhook_signature(headers, body):
        raise _bad_signature()

    payload = _safe_json(body) or {}
    items = payload.get("value") if isinstance(payload, dict) else None
    if not items:
        return {"status": "ignored", "reason": "no notifications"}
    imported = []
    for item in items:
        if not isinstance(item, dict):
            continue
        resource = item.get("resource") or ""
        # Resource looks like "me/onlineMeetings/{id}/recordings/{rid}"
        # We import the meeting id (the first segment after onlineMeetings).
        parts = resource.split("/")
        try:
            online_meeting_index = parts.index("onlineMeetings")
            meeting_id = parts[online_meeting_index + 1]
        except (ValueError, IndexError):
            continue
        try:
            meeting = await teams_service.import_recording(
                meeting_id, None, session=None
            )
            imported.append({"recording_id": meeting_id, "meeting_id": meeting.id})
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "teams.webhook_import_failed",
                extra={"online_meeting_id": meeting_id},
            )
            imported.append({"recording_id": meeting_id, "error": str(exc)})
    return {"status": "processed", "imported": imported}


# ---------------------------------------------------------------------------
# Google Drive change notifications
# ---------------------------------------------------------------------------


@router.post("/google_meet")
async def google_meet_webhook(request: Request) -> dict[str, Any]:
    body = await _read_body(request)
    headers = {k: v for k, v in request.headers.items()}

    if not google_service.is_configured() or not google_service.verify_webhook_signature(headers, body):
        raise _bad_signature()

    # Drive change notifications don't include a recording id in the
    # body; the channel id is in headers. The auto-import poll job
    # will pick up the new file on its next tick. Acknowledge here.
    return JSONResponse(
        status_code=200,
        content={
            "status": "acknowledged",
            "channel_id": headers.get("X-Goog-Channel-ID") or headers.get("x-goog-channel-id"),
        },
    )
