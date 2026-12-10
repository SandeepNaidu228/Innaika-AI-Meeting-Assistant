from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str = "ok"
    db: str = "ok"
    whisper_available: bool
    diarization_available: bool
    # Active LLM provider ("gemini" | "ollama") so the health
    # endpoint shows which backend the summary / action-item / chat
    # generation calls are using.
    llm_provider: str = ""
    ollama_available: bool = False
    # Phase 7: was a placeholder ``str`` in Phase 1; promoted to a
    # real ``bool`` probe (ChromaService.ping with a 2 s timeout).
    chroma: bool = False
    # Phase 6 placeholder — the Jira integration is not yet wired,
    # so this is always False. The field is included now so the
    # frontend can render the per-integration card with a stable
    # schema.
    jira_available: bool = False
    integrations: dict[str, bool] = {}
