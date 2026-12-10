from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# This file is ``<repo>/backend/app/config.py``, so parent.parent is the
# ``backend/`` directory that holds the real ``local.db`` database and the
# ``storage/`` tree (recordings, processed audio, emails, chroma).
#
# ``.env`` and the defaults below document RELATIVE paths (e.g.
# ``sqlite+aiosqlite:///./local.db``, ``./storage``). SQLAlchemy / Path
# resolve those relative to the PROCESS WORKING DIRECTORY, so launching
# ``uvicorn`` from anywhere except ``backend/`` silently opens an empty
# database and the dashboard shows "Meetings (0)" with all previous
# recordings "gone". Anchoring the ``.env`` file and the relative paths to
# this directory makes the app open the SAME real local database no matter
# where it was started.
_BASE_DIR = Path(__file__).resolve().parent.parent
_ENV_FILE = _BASE_DIR / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: str = Field(
        default="sqlite+aiosqlite:///./test.db",
        alias="DATABASE_URL",
    )
    storage_dir: str = Field(default="./storage", alias="STORAGE_DIR")
    # Single-container deployments (Hugging Face Space serving the React SPA
    # from this FastAPI app). Empty = disabled; API-only behavior unchanged.
    serve_static_dir: str = Field(default="", alias="SERVE_STATIC_DIR")
    # Whisper model size. "medium" is the default for this project's
    # transcript-quality goals: it has a substantially lower WER on
    # noisy meeting audio than "base"/"small". On CPU-only machines it
    # is slower (see ``transcribe.py`` performance notes), so set
    # ``WHISPER_MODEL=small`` (or ``base``) to trade accuracy for speed.
    whisper_model: str = Field(default="medium", alias="WHISPER_MODEL")
    whisper_device: str = Field(default="cpu", alias="WHISPER_DEVICE")
    # Pin the transcription language. Whisper's automatic language
    # detection misfires on quiet/noisy meeting audio (it has detected
    # e.g. Armenian or Hindi on English recordings and then hallucinated
    # whole segments of that script). Defaulting to "en" removes that
    # failure mode entirely; set WHISPER_LANGUAGE="" to re-enable
    # auto-detection for genuinely multilingual meetings.
    whisper_language: str = Field(default="en", alias="WHISPER_LANGUAGE")
    # --- Decode quality (transcript completeness) ---
    # Beam size for decoding. The old greedy path (beam 1) misses words
    # on noisy audio; beam 5 recovers a meaningful amount of content at
    # a modest CPU cost. The default faster-whisper temperature fallback
    # list re-runs low-confidence segments with higher temperatures, so
    # quiet/overlapping speech is far less likely to be dropped.
    whisper_beam_size: int = Field(default=5, alias="WHISPER_BEAM_SIZE")
    # Silero VAD gate. True keeps the meeting free of "hallucinated"
    # speech from silence, but the default threshold (0.5) drops quiet
    # speakers. 0.35 is gentler: it keeps low-volume / overlapping
    # speech that the default VAD would cut, which was a major cause of
    # missing transcript content. Set WHISPER_VAD_FILTER=false to
    # disable VAD entirely.
    whisper_vad_filter: bool = Field(default=True, alias="WHISPER_VAD_FILTER")
    whisper_vad_threshold: float = Field(
        default=0.35, alias="WHISPER_VAD_THRESHOLD"
    )
    # faster-whisper skips a segment when the model is confident it is
    # not speech (``no_speech_prob > no_speech_threshold`` AND
    # ``avg_logprob < log_prob_threshold``). The defaults (0.6 / -1.0)
    # drop real quiet speech. Raising the confidence bar and lowering
    # the log-prob bar keeps those segments while still filtering clear
    # hallucinations. Set either to 0.0 / None to disable the skip.
    whisper_no_speech_threshold: float = Field(
        default=0.9, alias="WHISPER_NO_SPEECH_THRESHOLD"
    )
    whisper_log_prob_threshold: float = Field(
        default=-2.0, alias="WHISPER_LOG_PROB_THRESHOLD"
    )
    # Condition decoding on previously transcribed text so segment
    # boundaries keep conversational context (helps continuity at
    # segment starts). ``no_repeat_ngram_size`` guards against the
    # repetition loops that motivated the old ``False`` default.
    whisper_condition_on_previous_text: bool = Field(
        default=True, alias="WHISPER_CONDITION_ON_PREVIOUS_TEXT"
    )
    whisper_no_repeat_ngram_size: int = Field(
        default=3, alias="WHISPER_NO_REPEAT_NGRAM_SIZE"
    )
    # CTranslate2 quantization for whisper: "int8" is the CPU sweet
    # spot (memory-bandwidth bound; ~2-4x faster than float32 with
    # minimal WER impact). "float32"/"float16" available too.
    whisper_compute_type: str = Field(
        default="int8", alias="WHISPER_COMPUTE_TYPE"
    )
    # CTranslate2 intra-op threads for whisper. 0 = let CTranslate2
    # pick (usually all cores). Explicitly matching the physical core
    # count avoids oversubscription on hyperthreaded machines.
    whisper_cpu_threads: int = Field(
        default=0, alias="WHISPER_CPU_THREADS"
    )
    # Run transcription and diarization concurrently (asyncio.gather).
    # When False (default) they run SEQUENTIALLY, which is memory-safe:
    # ``medium``+ whisper and pyannote's WavLM embedding model each need
    # ~1-2GB resident, and on RAM-constrained machines (e.g. 8GB laptops)
    # running both at once causes native OOM segfaults. Sequential costs
    # wall-clock time (sum instead of max) but never exhausts memory.
    # Set true on machines with plenty of RAM (>=16GB) to overlap the
    # two CPU-bound stages.
    transcribe_diarize_concurrent: bool = Field(
        default=False, alias="TRANSCRIBE_DIARIZE_CONCURRENT"
    )
    # --- Fast transcription (turbo mode) ---
    # Load the cached CTranslate2 model without a network round-trip to
    # the HF hub. On slow/offline machines this cuts model load from
    # minutes to ~1s. Falls back to the normal (network) load when the
    # model is not cached yet.
    whisper_local_files_only: bool = Field(
        default=True, alias="WHISPER_LOCAL_FILES_ONLY"
    )
    # Word-level timestamps force an extra alignment pass that roughly
    # halves CPU transcription throughput, but they are REQUIRED for the
    # Teams-like transcript: per-word speaker assignment splits a
    # whisper segment at speaker boundaries (a single segment spanning
    # two speakers becomes two rows), and the word-level data is what
    # makes the alignment precise. Set false only when word-level data
    # is not needed and throughput matters more than speaker accuracy.
    whisper_word_timestamps: bool = Field(
        default=True, alias="WHISPER_WORD_TIMESTAMPS"
    )
    # Number of parallel local transcription workers (each transcribes
    # its own chunk of the audio). 0 = auto (min(4, cores // 2)).
    transcription_workers: int = Field(
        default=0, alias="TRANSCRIPTION_WORKERS"
    )
    # Audio shorter than this (seconds) is transcribed by a single
    # worker — parallel chunking would cost more than it saves.
    #
    # The default is 600s (10 min) for memory safety: parallel chunking
    # loads one Whisper model *per worker* (up to 4 by default), and on
    # RAM-constrained CPU-only machines (8GB laptops) a normal 3-minute
    # meeting transcribed with 4 simultaneous ``medium`` models leaves
    # almost no free RAM for the pyannote diarization that runs next
    # (which then fails with ``mkl_malloc: failed to allocate memory``).
    # One cached ``medium`` model produces identical output at ~1/4 the
    # peak memory. Set lower (e.g. 120) to parallelize shorter clips on
    # machines with plenty of RAM (>=16GB).
    transcription_parallel_min_seconds: float = Field(
        default=600.0, alias="TRANSCRIPTION_PARALLEL_MIN_SECONDS"
    )
    # --- Optional Groq cloud transcription ---
    # When GROQ_API_KEY is set, transcription is delegated to Groq's
    # Whisper endpoint (~200x realtime; a 42-min file in ~1 min). Long
    # audio is chunked client-side to stay under the 25MB free-tier
    # request limit. Falls back to local faster-whisper on any failure.
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_model: str = Field(
        default="whisper-large-v3-turbo", alias="GROQ_MODEL"
    )
    groq_base_url: str = Field(
        default="https://api.groq.com/openai/v1", alias="GROQ_BASE_URL"
    )
    # Chunk duration (minutes) per Groq upload request. 16kHz mono
    # speech FLAC is roughly 0.5-1MB/min, so 10 min stays well under
    # the 25MB free-tier cap while keeping the request count low.
    groq_chunk_minutes: int = Field(
        default=10, alias="GROQ_CHUNK_MINUTES"
    )
    # Maximum simultaneous Groq uploads (free tier allows 20 RPM).
    groq_max_parallel_requests: int = Field(
        default=4, alias="GROQ_MAX_PARALLEL_REQUESTS"
    )
    # Hard cap (bytes) per Groq request — 25MB free tier minus headroom.
    groq_max_bytes_per_request: int = Field(
        default=24_000_000, alias="GROQ_MAX_BYTES_PER_REQUEST"
    )
    hf_token: str = Field(default="", alias="HF_TOKEN")
    enable_diarization: bool = Field(default=True, alias="ENABLE_DIARIZATION")
    # Diarization pipeline checkpoint. "pyannote/speaker-diarization-3.1"
    # is the classic agglomerative-clustering model; on clean 1-2 speaker
    # audio it auto-counts correctly. "pyannote/speaker-diarization-community-1"
    # (pyannote.audio 4.x) is the newer VBx-clustering + PLDA + overlap-
    # excluded-embedding model — it handles similar voices, short turns
    # and overlaps far better, and reliably separates every speaker when
    # paired with an exact speaker count (DIARIZATION_MIN_SPEAKERS ==
    # DIARIZATION_MAX_SPEAKERS == N). Community-1 therefore auto-counts
    # LOW by design (conservative), so for meetings where you know the
    # headcount set the two bounds to N. Defaults to community-1 for the
    # best accuracy.
    diarization_pipeline: str = Field(
        default="pyannote/speaker-diarization-community-1",
        alias="DIARIZATION_PIPELINE",
    )
    # pyannote device: "auto" (let pyannote/torch decide), "cpu", or
    # "cuda". CPU-only installs are the common case; pinning avoids
    # any auto-detect overhead.
    diarization_device: str = Field(
        default="auto", alias="DIARIZATION_DEVICE"
    )
    # PyTorch intra-op threads for diarization (+ embeddings, which
    # share torch). 0 = use the PHYSICAL core count (logical/2). Default
    # torch is conservative (half the cores), which leaves real speed on
    # the table; but we deliberately bound to physical cores instead of
    # all logical ones because every MKL/OpenMP thread allocates its own
    # scratch buffers and over-subscription inflates diarization peak RAM
    # on RAM-constrained machines.
    diarization_num_threads: int = Field(
        default=0, alias="DIARIZATION_NUM_THREADS"
    )
    # Maximum wall-clock seconds the pipeline waits for pyannote diarization
    # before giving up and falling back to transcription-only output (synthetic
    # speaker labels). Diarization on CPU is slow (roughly 2-4x realtime), so
    # without a generous bound a normal meeting would time out and lose its
    # speaker labels. On timeout the meeting still reaches READY with
    # synthetic speaker labels.
    diarization_timeout: float = Field(
        default=1800.0, alias="DIARIZATION_TIMEOUT"
    )
    # Fast-mode cap for the diarization wait. pyannote on CPU runs at
    # ~0.6x realtime, so on a 42-min recording it needs ~70 min and can
    # never finish inside a small budget. 0 = use ``diarization_timeout``
    # (the old behavior). The default 240s keeps long meetings fast:
    # pyannote gets up to 4 minutes, and anything longer falls back to
    # the synthetic speaker-label heuristic so the meeting reaches READY
    # in ~4-6 minutes instead of ~30.
    diarization_max_wait: float = Field(
        default=600.0, alias="DIARIZATION_MAX_WAIT"
    )
    # Number of distinct synthetic speaker labels the fallback heuristic
    # (used when real diarization is unavailable/times out) may produce.
    # Deliberately NOT hard-coded to 3: a meeting with more participants
    # should still be able to surface SPEAKER_03, SPEAKER_04, ... up to
    # this bound. Bounded (and configurable) so the fallback never grows
    # an absurd label set. Real diarization labels are never limited by
    # this — pyannote's own output is preserved verbatim.
    diarization_synthetic_max_speakers: int = Field(
        default=8, alias="DIARIZATION_SYNTHETIC_MAX_SPEAKERS"
    )
    # Speaker-count bounds passed to the pyannote pipeline call. Without
    # them, pyannote 3.1 estimates the speaker count itself using its
    # default agglomerative-clustering threshold, which systematically
    # UNDER-counts on meeting audio (acoustically similar voices get
    # merged — e.g. 6 real speakers detected as 5). Passing an explicit
    # range constrains the clustering search space so every distinct
    # voice can get its own label. Both default to a generous meeting
    # range; set DIARIZATION_MIN_SPEAKERS/DIARIZATION_MAX_SPEAKERS to 0
    # to disable a bound (restoring pure auto-detection).
    diarization_min_speakers: int = Field(
        default=2, alias="DIARIZATION_MIN_SPEAKERS"
    )
    diarization_max_speakers: int = Field(
        default=8, alias="DIARIZATION_MAX_SPEAKERS"
    )
    # Agglomerative-clustering distance threshold for pyannote's speaker
    # embeddings. The model default (~0.715) merges acoustically similar
    # voices into one cluster — the direct cause of under-counting (e.g.
    # 6 real speakers detected as 5). Lower values split more
    # aggressively. 0 = keep the model default. Only applies to the 3.1
    # (AgglomerativeClustering) pipeline; community-1/VBx is left at its
    # own tuned defaults (set DIARIZATION_PIPELINE=speaker-diarization-3.1
    # to use this knob). NOTE: on very clean 1-2 speaker audio a low
    # threshold can over-split one voice into several labels; if that
    # matters more than multi-speaker recall, raise this or set 0.
    diarization_cluster_threshold: float = Field(
        default=0.65, alias="DIARIZATION_CLUSTER_THRESHOLD"
    )
    # Minimum number of embedding chunks a cluster must contain. The
    # model default (12) absorbs small clusters, but empirically on
    # multi-speaker meeting audio lowering it makes agglomerative
    # clustering LESS reliable (it destabilizes the split points and can
    # re-merge similar speakers), so the default here is 0 = model
    # default. Only lower it if brief speakers are being missed AND
    # raising the count isn't achievable via DIARIZATION_MIN_SPEAKERS.
    diarization_min_cluster_size: int = Field(
        default=0, alias="DIARIZATION_MIN_CLUSTER_SIZE"
    )
    smtp_host: str = Field(default="localhost", alias="SMTP_HOST")
    smtp_port: int = Field(default=1025, alias="SMTP_PORT")
    smtp_user: str = Field(default="", alias="SMTP_USER")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from: str = Field(default="ama@example.com", alias="SMTP_FROM")
    # Automatically send the full meeting summary email (summary +
    # transcript + action items + Jira links) to the participants once
    # the pipeline finishes. When no SMTP server is reachable the
    # email is saved to disk (see ``EMAIL_FALLBACK_TO_DISK``).
    email_auto_send: bool = Field(default=True, alias="EMAIL_AUTO_SEND")
    # Optional comma-separated override recipients for the automatic
    # summary email. Empty → meeting participants with an email
    # address.
    email_auto_recipients: str = Field(
        default="", alias="EMAIL_AUTO_RECIPIENTS"
    )
    cors_origins: str = Field(default="http://localhost:5173", alias="CORS_ORIGINS")
    chroma_persist_dir: str = Field(default="./storage/chroma", alias="CHROMA_PERSIST_DIR")
    max_upload_mb: int = Field(default=500, alias="MAX_UPLOAD_MB")

    # --- Admin authentication (development login gate) ---
    # Credentials are sourced from env / .env and are NEVER hard-coded in the
    # frontend. ``admin_password`` defaults to empty so the gate is closed until
    # it is configured — set ADMIN_USERNAME / ADMIN_PASSWORD in ``.env``.
    admin_username: str = Field(default="admin", alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", alias="ADMIN_PASSWORD")
    # HMAC secret used to sign session cookies. Override via SECRET_KEY in
    # production; the default is intentionally insecure (local dev only).
    secret_key: str = Field(default="dev-insecure-change-me", alias="SECRET_KEY")
    session_cookie_name: str = Field(
        default="ama_session", alias="SESSION_COOKIE_NAME"
    )
    session_lifetime_seconds: int = Field(
        default=86400, alias="SESSION_LIFETIME_SECONDS"
    )
    # Set true behind HTTPS so the browser only sends the cookie over TLS.
    session_cookie_secure: bool = Field(
        default=False, alias="SESSION_COOKIE_SECURE"
    )

    disable_autopipeline: bool = Field(
        default=False, alias="DISABLE_AUTOPIPELINE"
    )
    # Upper bound on how many meeting pipelines may run at the same time.
    #
    # Pipeline tasks themselves already run concurrently (each upload gets
    # its own asyncio task), but the CPU/RAM-heavy stages are shared: the
    # transcription + embedding stages hold big model stacks (a cached
    # ``medium`` Whisper model is ~1.5-2GB) and concurrent meetings contend
    # for them. This cap tries to ensure 3-5 meetings can process together
    # while the rest WAIT for a free slot instead of racing and crashing the
    # newer upload. Set to 1 to serialize processing completely, or larger
    # on machines with plenty of RAM/cores.
    max_concurrent_pipelines: int = Field(
        default=4, ge=1, alias="MAX_CONCURRENT_PIPELINES"
    )
    # On startup, automatically resume meetings whose pipeline was
    # interrupted by a server restart (crash/reload/deploy). The
    # pipeline runs as an in-process asyncio task, so a restart kills
    # any in-flight transcription/diarization. Resume skips stages
    # whose outputs already exist: a meeting interrupted mid-audio
    # restarts from scratch, while one interrupted after transcription
    # jumps straight to the remaining LLM hooks (summary / action
    # items / Jira / embeddings / email). Set false to keep the old
    # "mark FAILED, user clicks Reprocess" behavior.
    auto_resume_interrupted_meetings: bool = Field(
        default=True, alias="AUTO_RESUME_INTERRUPTED_MEETINGS"
    )
    email_per_assignee: bool = Field(
        default=True, alias="EMAIL_PER_ASSIGNEE"
    )
    email_fallback_to_disk: bool = Field(
        default=True, alias="EMAIL_FALLBACK_TO_DISK"
    )

    # --- Phase 3: Zoom ---
    zoom_auto_import: bool = Field(default=False, alias="ZOOM_AUTO_IMPORT")
    zoom_poll_interval_min: int = Field(default=15, alias="ZOOM_POLL_INTERVAL_MIN")
    zoom_account_id: str = Field(default="", alias="ZOOM_ACCOUNT_ID")
    zoom_client_id: str = Field(default="", alias="ZOOM_CLIENT_ID")
    zoom_client_secret: str = Field(default="", alias="ZOOM_CLIENT_SECRET")
    zoom_webhook_secret: str = Field(default="", alias="ZOOM_WEBHOOK_SECRET")

    # --- Phase 3: Microsoft Teams ---
    teams_auto_import: bool = Field(default=False, alias="TEAMS_AUTO_IMPORT")
    teams_poll_interval_min: int = Field(
        default=15, alias="TEAMS_POLL_INTERVAL_MIN"
    )
    tenant_id: str = Field(default="", alias="TENANT_ID")
    teams_client_id: str = Field(default="", alias="TEAMS_CLIENT_ID")
    teams_client_secret: str = Field(default="", alias="TEAMS_CLIENT_SECRET")

    # --- Phase 3: Google Meet ---
    google_meet_auto_import: bool = Field(
        default=False, alias="GOOGLE_MEET_AUTO_IMPORT"
    )
    google_meet_poll_interval_min: int = Field(
        default=15, alias="GOOGLE_MEET_POLL_INTERVAL_MIN"
    )
    google_service_account_json: str = Field(
        default="", alias="GOOGLE_SERVICE_ACCOUNT_JSON"
    )
    google_oauth_refresh_token: str = Field(
        default="", alias="GOOGLE_OAUTH_REFRESH_TOKEN"
    )
    google_client_id: str = Field(default="", alias="GOOGLE_CLIENT_ID")
    google_client_secret: str = Field(default="", alias="GOOGLE_CLIENT_SECRET")
    google_webhook_secret: str = Field(default="", alias="GOOGLE_WEBHOOK_SECRET")

    # --- LLM provider switch ---
    llm_provider: str = Field(default="gemini", alias="LLM_PROVIDER")  # "gemini" | "ollama"

    # --- Gemini ---
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.5-flash", alias="GEMINI_MODEL")
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta",
        alias="GEMINI_BASE_URL",
    )

    # --- Phase 4: LLM (Ollama) ---
    ollama_base_url: str = Field(
        default="http://localhost:11434", alias="OLLAMA_BASE_URL"
    )
    ollama_model: str = Field(default="llama3:8b", alias="OLLAMA_MODEL")
    llm_temperature: float = Field(default=0.2, alias="LLM_TEMPERATURE")
    llm_max_retries: int = Field(default=3, alias="LLM_MAX_RETRIES")
    # Timeout for a single Ollama ``/api/generate`` call. The LLM client
    # enforces this with ``asyncio.wait_for`` in addition to the httpx
    # read timeout, so a hung Ollama can never wedge the pipeline or the
    # auto-finalize scheduler job. On a CPU-only machine (or while the
    # model is still being pulled on first use) a summary generation can
    # take several minutes, so the default is deliberately generous. When
    # a call times out, the pipeline's automatic-retry job
    # (``scheduler.run_auto_finalize``) re-attempts it.
    ollama_timeout: float = Field(default=900.0, alias="OLLAMA_TIMEOUT")
    # Ollama generation options:
    # - ``ollama_num_ctx`` bounds the context window (must comfortably
    #   fit the transcript characters sent to the model — see the
    #   ``_MAX_TRANSCRIPT_CHARS`` caps in the summarize / action-items
    #   services).
    # - ``ollama_num_threads`` controls CPU parallelism (0 = Ollama's
    #   default).
    # - ``ollama_num_predict`` caps the number of output tokens so a
    #   rambling model cannot generate for minutes on end (the #1 cause
    #   of multi-minute generations on CPU-only machines).
    ollama_num_ctx: int = Field(default=8192, alias="OLLAMA_NUM_CTX")
    ollama_num_threads: int = Field(default=0, alias="OLLAMA_NUM_THREADS")
    ollama_num_predict: int = Field(default=1024, alias="OLLAMA_NUM_PREDICT")
    # When false, the pipeline does not auto-summarize after READY. The
    # manual ``POST /summary/regenerate`` endpoint still works. Tests use
    # this to keep the pipeline deterministic.
    enable_summary_pipeline: bool = Field(
        default=True, alias="ENABLE_SUMMARY_PIPELINE"
    )
    # Phase 5: when false, the pipeline does not auto-extract action
    # items after the meeting is ready. The manual ``POST /action-items``
    # endpoint still works. Tests use this to keep the pipeline
    # deterministic.
    enable_action_item_pipeline: bool = Field(
        default=True, alias="ENABLE_ACTION_ITEM_PIPELINE"
    )

    # --- Automatic finalize (summary + action items retry) ---
    # The pipeline attempts the LLM hooks once when a meeting reaches
    # READY. If Ollama is temporarily unavailable or too slow at that
    # moment, the meeting stays READY but has no summary / action items.
    # The scheduler's ``run_auto_finalize`` job periodically re-attempts
    # those meetings so the outputs appear automatically once Ollama is
    # back.
    enable_auto_finalize: bool = Field(
        default=True, alias="ENABLE_AUTO_FINALIZE"
    )
    auto_finalize_interval_min: int = Field(
        default=2, alias="AUTO_FINALIZE_INTERVAL_MIN"
    )
    # Minimum minutes to wait after the most recent SUMMARIZE /
    # EXTRACT_ACTIONS attempt before retrying it, so a down Ollama is
    # not hammered on every tick.
    auto_finalize_retry_min: int = Field(
        default=5, alias="AUTO_FINALIZE_RETRY_MIN"
    )

    # --- Phase 6: Jira integration ---
    jira_auto_push: bool = Field(default=False, alias="JIRA_AUTO_PUSH")
    jira_base_url: str = Field(default="", alias="JIRA_BASE_URL")
    jira_user_email: str = Field(default="", alias="JIRA_USER_EMAIL")
    jira_api_token: str = Field(default="", alias="JIRA_API_TOKEN")
    jira_project_key: str = Field(default="MEET", alias="JIRA_PROJECT_KEY")

    # --- Phase 7: RAG embeddings + chat ---
    # Embedding model + device. The default
    # ``sentence-transformers/all-MiniLM-L6-v2`` is the spec §8
    # default; tests stub the model via the ``Embedder`` constructor.
    embedding_model: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2",
        alias="EMBEDDING_MODEL",
    )
    embedding_device: str = Field(default="cpu", alias="EMBEDDING_DEVICE")
    # When false, the pipeline does not auto-embed after the summary
    # is generated. The chat/search endpoints still work for any
    # chunks that were already persisted. Tests use this to keep the
    # pipeline deterministic.
    enable_embeddings_pipeline: bool = Field(
        default=True, alias="ENABLE_EMBEDDINGS_PIPELINE"
    )
    # Similarity threshold below which a chat retrieval is considered
    # "no relevant context" → the chat route returns the
    # "I couldn't find anything about that in this meeting." fallback.
    chat_similarity_threshold: float = Field(
        default=0.3, alias="CHAT_SIMILARITY_THRESHOLD"
    )

    @model_validator(mode="after")
    def _anchor_relative_paths(self) -> "Settings":
        """Resolve cwd-relative database/storage/chroma paths to the base.

        ``.env`` documents e.g. ``DATABASE_URL=sqlite+aiosqlite:///./local.db``
        and ``STORAGE_DIR=./storage`` as RELATIVE to the process working
        directory. That makes the app open an empty database when launched
        from anywhere except ``backend/`` (the dashboard then shows
        "Meetings (0)" and previous recordings disappear). Rewriting the
        relative paths against :data:`_BASE_DIR` makes startup deterministic
        and keeps the existing data reachable regardless of working dir.

        Absolute values (e.g. Postgres URLs, a container's ``/app/storage``)
        are left untouched.
        """
        # --- SQLite database URL ---
        url = self.database_url
        sqlite_prefix = "sqlite+aiosqlite:///"
        if url.startswith(sqlite_prefix):
            rest = url[len(sqlite_prefix):]
            # ``rest`` is the file path. Skip absolute paths (start with "/")
            # and the in-memory target so they stay untouched.
            if rest and rest != ":memory:" and not rest.startswith("/"):
                anchored = str((_BASE_DIR / rest).resolve().as_posix())
                self.database_url = f"{sqlite_prefix}{anchored}"
        # --- Storage + Chroma directories ---
        if not Path(self.storage_dir).is_absolute():
            self.storage_dir = str(_BASE_DIR / self.storage_dir)
        if not Path(self.chroma_persist_dir).is_absolute():
            self.chroma_persist_dir = str(_BASE_DIR / self.chroma_persist_dir)
        return self

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def storage_path(self) -> Path:
        return Path(self.storage_dir).resolve()

    @property
    def recordings_dir(self) -> Path:
        return self.storage_path / "recordings"

    @property
    def processed_dir(self) -> Path:
        return self.storage_path / "processed"

    @property
    def emails_dir(self) -> Path:
        return self.storage_path / "emails"

    @property
    def chroma_path(self) -> Path:
        return Path(self.chroma_persist_dir).resolve()


@lru_cache
def get_settings() -> Settings:
    return Settings()
