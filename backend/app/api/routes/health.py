from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.schemas.health import HealthResponse
from app.services.chroma import get_chroma
from app.services.diarize import diarization_is_available
from app.services.integrations import google_meet as google_service
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service
from app.services.jira import JiraClient
from app.services.llm import get_llm_client
from app.services.transcribe import whisper_is_available

router = APIRouter(prefix="/api/health", tags=["health"])


@router.get("", response_model=HealthResponse)
async def health(session: AsyncSession = Depends(get_db)) -> HealthResponse:
    settings = get_settings()
    db_status = "ok"
    try:
        await session.execute(text("SELECT 1"))
    except Exception:
        db_status = "error"
    chroma = get_chroma()

    # Ollama probe: short timeout (2s) so the health endpoint stays
    # snappy even when Ollama is down. The OllamaClient.is_available
    # helper swallows all errors and returns False.
    ollama = get_llm_client()
    ollama_ok = False
    try:
        ollama_ok = await ollama.is_available()
    except Exception:  # noqa: BLE001
        ollama_ok = False

    # Jira probe (Phase 6): same short-timeout pattern. The probe
    # pings ``GET /rest/api/3/myself`` with Basic auth, so it
    # confirms both that the credentials are configured AND that
    # the Jira instance is reachable. A 401/500 → False; a 200 →
    # True.
    jira_ok = False
    try:
        jira_ok = await JiraClient().is_available()
    except Exception:  # noqa: BLE001
        jira_ok = False

    # Phase 7: chroma probe (2 s timeout, parity with the other
    # integration probes). Returns True iff the persistent client
    # is reachable AND a trivial collection query completes.
    chroma_ok = False
    try:
        chroma_ok = await chroma.ping()
    except Exception:  # noqa: BLE001
        chroma_ok = False

    return HealthResponse(
        status="ok",
        db=db_status,
        whisper_available=whisper_is_available(),
        diarization_available=diarization_is_available(settings.hf_token),
        llm_provider=settings.llm_provider,
        ollama_available=ollama_ok,
        jira_available=jira_ok,
        chroma=chroma_ok,
        integrations={
            "zoom": zoom_service.is_configured(),
            "teams": teams_service.is_configured(),
            "google_meet": google_service.is_configured(),
            "jira": jira_ok,
        },
    )
