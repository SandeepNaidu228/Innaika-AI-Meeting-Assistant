import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.config import get_settings
from app.db import get_db, get_session_factory
from app.models import (
    ActionItem,
    EmbeddingChunk,
    JiraLink,
    JobRun,
    Meeting,
    MeetingSource,
    MeetingStatus,
    Notification,
    Participant,
    SpeakerMapping,
    Summary,
    TranscriptSegment,
)
from app.pipeline import start_pipeline_background
from app.schemas.meeting import MeetingListResponse, MeetingRead
from app.services.job_registry import get_registry
from app.services.storage import get_storage

logger = logging.getLogger("ama.routes.meetings")

router = APIRouter(prefix="/api/meetings", tags=["meetings"])

ALLOWED_MIME_TYPES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "video/mp4",
    "audio/webm",
    "video/webm",
    # Extended formats (the extension check below is the primary gate;
    # these cover the MIME types browsers commonly send for each).
    "audio/mp4",
    "audio/x-m4a",
    "video/x-m4v",
    "video/quicktime",
    "audio/aac",
    "audio/x-aac",
    "audio/ogg",
    "audio/x-ogg",
    "video/ogg",
    "audio/opus",
    "audio/flac",
    "audio/x-flac",
    "audio/x-ms-wma",
    "video/x-msvideo",
    "video/mpeg",
    "video/x-matroska",
    "audio/x-matroska",
    "video/3gpp",
    "audio/3gpp",
}

ALLOWED_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".mp4",
    ".webm",
    ".m4a",
    ".m4b",
    ".m4v",
    ".mov",
    ".mkv",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".wma",
    ".mpg",
    ".mpeg",
    ".avi",
    ".3gp",
}


def _ext_of(filename: str) -> str:
    return Path(filename).suffix.lower()


_MEDIA_TYPE_BY_EXT: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".webm": "audio/webm",
    ".mkv": "video/x-matroska",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
    ".wma": "audio/x-ms-wma",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".avi": "video/x-msvideo",
    ".3gp": "video/3gpp",
}


def _media_type_for(ext: str) -> str:
    return _MEDIA_TYPE_BY_EXT.get(ext, "application/octet-stream")


@router.post("", response_model=MeetingRead, status_code=status.HTTP_201_CREATED)
async def upload_meeting(
    file: UploadFile = File(...),
    title: str = Form(...),
    session: AsyncSession = Depends(get_db),
) -> MeetingRead:
    settings = get_settings()
    storage = get_storage()

    if not title or not title.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MISSING_TITLE",
                "message": "title is required",
                "details": {},
            },
        )

    ext = _ext_of(file.filename or "")
    mime = (file.content_type or "").lower()
    if ext not in ALLOWED_EXTENSIONS and mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "code": "UNSUPPORTED_MEDIA_TYPE",
                "message": f"Unsupported file type: ext={ext}, mime={mime}",
                "details": {"ext": ext, "mime": mime},
            },
        )

    contents = await file.read()
    if len(contents) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": f"File exceeds {settings.max_upload_mb} MB",
                "details": {"max_bytes": settings.max_upload_bytes},
            },
        )

    meeting_id = str(uuid.uuid4())
    storage_key = f"{meeting_id}{ext if ext else '.bin'}"
    relative_path = await storage.save_bytes(
        contents, storage_key, subdir="recordings"
    )

    meeting = Meeting(
        id=meeting_id,
        title=title.strip(),
        status=MeetingStatus.UPLOADED,
        source=MeetingSource.UPLOAD,
        original_filename=file.filename,
        storage_path=relative_path,
        started_at=datetime.utcnow(),
    )
    session.add(meeting)
    await session.commit()
    await session.refresh(meeting)

    if not get_settings().disable_autopipeline:
        start_pipeline_background(meeting.id)

    return MeetingRead.model_validate(meeting)


@router.get("", response_model=MeetingListResponse)
async def list_meetings(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    q: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> MeetingListResponse:
    stmt = select(Meeting).order_by(Meeting.created_at.desc())
    count_stmt = select(func.count(Meeting.id))
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(Meeting.title.ilike(pattern))
        count_stmt = count_stmt.where(Meeting.title.ilike(pattern))
    total = (await session.execute(count_stmt)).scalar_one()
    stmt = stmt.limit(limit).offset(offset)
    rows = (await session.execute(stmt)).scalars().unique().all()
    return MeetingListResponse(
        items=[MeetingRead.model_validate(m) for m in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{meeting_id}", response_model=MeetingRead)
async def get_meeting(
    meeting: Meeting = Depends(get_meeting_or_404),
) -> MeetingRead:
    return MeetingRead.model_validate(meeting)


@router.delete("/{meeting_id}", status_code=status.HTTP_200_OK)
async def delete_meeting(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    # Cancel any in-flight pipeline task so it cannot resurrect the
    # meeting (or write transcript/embedding rows) after deletion.
    get_registry().cancel(meeting.id)

    # Delete all rows that reference the meeting. The ORM relationships
    # cascade for participants/segments/speaker_mappings/job_runs, but
    # several tables (summaries, action_items, jira_links,
    # embedding_chunks, notifications) are not declared as ORM
    # relationships, so delete them explicitly. SQLite does not enforce
    # FK cascades by default, so this must be done in application code.
    for model in (
        EmbeddingChunk,
        JiraLink,
        ActionItem,
        Summary,
        Notification,
        TranscriptSegment,
        SpeakerMapping,
        Participant,
    ):
        await session.execute(
            delete(model).where(model.meeting_id == meeting.id)
        )
    # Job runs reference the meeting with ondelete CASCADE; clear them
    # explicitly too (job_registry rows are DB-backed).
    await session.execute(delete(JobRun).where(JobRun.meeting_id == meeting.id))

    await session.delete(meeting)
    await session.commit()

    # Remove the audio file and the search-index vectors (best effort —
    # the DB is the source of truth, so failures here are only logged).
    try:
        await get_storage().delete(meeting.storage_path)
    except Exception:  # noqa: BLE001
        logger.warning(
            "meetings.delete_file_failed",
            extra={"meeting_id": meeting.id},
        )
    try:
        from app.services.chroma import get_chroma

        await get_chroma().delete_by_meeting_id(meeting.id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "meetings.delete_chroma_failed",
            extra={"meeting_id": meeting.id},
        )

    return {"status": "deleted", "meeting_id": meeting.id}


_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single-range Range header. Returns (start, end) inclusive,
    or None if the range is unsatisfiable. Raises ValueError on malformed input.
    """
    match = _RANGE_RE.match(header.strip())
    if not match:
        raise ValueError("malformed range")
    start_s, end_s = match.group(1), match.group(2)
    if start_s == "" and end_s == "":
        raise ValueError("malformed range")
    if start_s == "":
        # Suffix range: last N bytes
        suffix = int(end_s)
        if suffix <= 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    if start < 0 or end < start or start >= file_size:
        return None
    if end >= file_size:
        end = file_size - 1
    return start, end


@router.get("/{meeting_id}/audio")
async def stream_audio(
    request: Request,
    meeting: Meeting = Depends(get_meeting_or_404),
) -> Response:
    storage = get_storage()
    if not storage.exists(meeting.storage_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "AUDIO_NOT_FOUND",
                "message": "Audio file not found on disk",
                "details": {},
            },
        )
    abs_path = storage.absolute_path(meeting.storage_path)
    file_size = abs_path.stat().st_size
    ext = _ext_of(meeting.original_filename or abs_path.suffix)
    media_type = _media_type_for(ext)

    range_header = request.headers.get("range") or request.headers.get("Range")

    if range_header is None:
        def iterfile():
            with open(abs_path, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk

        return StreamingResponse(
            iterfile(),
            media_type=media_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size),
            },
        )

    try:
        parsed = _parse_range(range_header, file_size)
    except ValueError:
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if parsed is None:
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    start, end = parsed
    content_length = end - start + 1

    def iter_range():
        with open(abs_path, "rb") as f:
            f.seek(start)
            remaining = content_length
            while remaining > 0:
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        iter_range(),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type=media_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(content_length),
        },
    )


@router.post("/{meeting_id}/reprocess")
async def reprocess_meeting(
    response: Response,
    meeting: Meeting = Depends(get_meeting_or_404),
    cancel: bool = Query(default=False, description="Cancel any in-flight pipeline task"),
    full: bool = Query(
        default=False,
        description=(
            "Re-run the ENTIRE pipeline from scratch: delete the existing "
            "transcript, summary, action items, Jira links and search index, "
            "then re-transcribe, re-diarize and re-generate everything."
        ),
    ),
) -> dict[str, str]:
    registry = get_registry()

    if cancel:
        if not registry.cancel(meeting.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "NO_RUNNING_JOB",
                    "message": "No in-flight pipeline task to cancel",
                    "details": {},
                },
            )
        # Mark the meeting as FAILED with the cancellation note. The
        # pipeline uses conditional updates (only set FAILED/READY if
        # status is PROCESSING) so it will not overwrite this FAILED state.
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(
                update(Meeting)
                .where(Meeting.id == meeting.id)
                .values(
                    status=MeetingStatus.FAILED,
                    error_message="Cancelled by user",
                )
            )
            await session.commit()
        response.status_code = status.HTTP_200_OK
        return {"status": "cancelled", "meeting_id": meeting.id}

    if meeting.status == MeetingStatus.PROCESSING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ALREADY_PROCESSING",
                "message": "Meeting is already being processed",
                "details": {},
            },
        )

    if full:
        # Full retry: wipe every derived artifact and reset the meeting
        # so the pipeline re-runs EVERY stage (transcription,
        # diarization, summary, action items, Jira, embeddings, email)
        # from the raw audio. The resume path is deliberately NOT used
        # here — the user asked for a from-scratch redo.
        factory = get_session_factory()
        async with factory() as session:
            for model in (
                EmbeddingChunk,
                JiraLink,
                ActionItem,
                Summary,
                TranscriptSegment,
            ):
                await session.execute(
                    delete(model).where(model.meeting_id == meeting.id)
                )
            await session.execute(
                update(Meeting)
                .where(Meeting.id == meeting.id)
                .values(
                    status=MeetingStatus.UPLOADED,
                    error_message=None,
                    processing_stage=None,
                )
            )
            await session.commit()
        # Drop the meeting's vectors from the search index (best effort).
        try:
            from app.services.chroma import get_chroma

            await get_chroma().delete_by_meeting_id(meeting.id)
        except Exception:  # noqa: BLE001
            logger.warning(
                "meetings.reprocess_full_chroma_failed",
                extra={"meeting_id": meeting.id},
            )
        start_pipeline_background(meeting.id, resume=False)
        response.status_code = status.HTTP_202_ACCEPTED
        return {"status": "queued", "meeting_id": meeting.id}

    # If the transcript was already produced (e.g. the pipeline was
    # interrupted after transcription but before the LLM hooks, or a
    # previous run failed part-way), resume instead of re-running the
    # expensive audio stages. The post-READY hooks (summary, action
    # items, Jira, embeddings, email) are idempotent and only fill in
    # what is missing, so a long meeting recovers in minutes instead of
    # being re-transcribed and re-diarized from scratch.
    factory = get_session_factory()
    async with factory() as session:
        seg_count = (
            await session.execute(
                select(func.count(TranscriptSegment.id)).where(
                    TranscriptSegment.meeting_id == meeting.id
                )
            )
        ).scalar_one()
    start_pipeline_background(meeting.id, resume=seg_count > 0)
    response.status_code = status.HTTP_202_ACCEPTED
    return {"status": "queued", "meeting_id": meeting.id}
