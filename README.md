# AI Meeting Assistant

Full-stack, local-first web application that automates the full meeting lifecycle: record or ingest meetings, transcribe with speaker identification, summarize and extract action items via an LLM (Gemini by default, or local Ollama / Llama3), email summaries to attendees, push action items to Jira, and provide RAG-based natural-language Q&A over the corpus of past meetings (ChromaDB).

> **Status:** Phase 8 (final) — all 8 build phases complete. See `PROGRESS.md` for the per-phase summary, `docs/spec.md` for the requirements, and `docs/e2e-report.md` for the end-to-end pipeline report.

---

## Table of Contents

- [Architecture](#architecture)
- [Quickstart](#quickstart)
- [Environment variables](#environment-variables)
- [Running tests](#running-tests)
- [Services](#services)
- [Known limitations](#known-limitations)
- [Project layout](#project-layout)

---

## Architecture

### High-level diagram

```
                              +-----------------+
                              |  Browser (SPA)  |
                              |  React + Vite   |
                              +--------+--------+
                                       |
                                       |  /api/*  (proxied via Vite dev server)
                                       v
+----------+     +------------+    +----------------+    +-------------+
| ffmpeg   | --> | faster-    | -> | Ollama (Llama3)| -> | Summary /   |
| audio    |     | whisper    |    | LLM            |    | Action items|
| preprocess    | transcribe |    | localhost:11434|    +-------------+
+----------+     +-----+------+    +----------------+
                          |                |
                          v                v
                 +----------------+  +---------------+
                 | pyannote.audio |  | ChromaDB      |
                 | diarization    |  | vector store  |
                 +-------+--------+  +-------+-------+
                         |                   |
                         v                   v
              +-------------------------+   +---+
              | SQLite (local.db)       |   |   |
              | meetings, segments,     |   |   |
              | summaries, actions,     |   |   |
              | embeddings, etc.        |   |   |
              +-------------------------+   |   |
                                            |   |
              +--------------+              |   |
              | Jira (cloud) |<-------------+   |
              | REST API v3  |   (Phase 6)      |
              +--------------+                  |
                                                 |
              +--------------+                  |
              | Zoom / Teams |   (Phase 3)      |
              | Google Meet  |   webhooks +     |
              | webhooks     |   poller         |
              +--------------+                  |
                                                 |
              +--------------+                  |
              | SMTP / .eml  |  (Phase 2)       |
              | per-assignee |                  |
              | email        |                  |
              +--------------+                  |
```

### Data flow

1. **Upload** (`POST /api/meetings`): the browser sends a multipart form with a title + an audio/video file. The backend stores the file in `storage/recordings/{uuid}.{ext}` and creates a `Meeting` row with `status=UPLOADED`. The pipeline is enqueued via `BackgroundTasks`.
2. **Transcribe** (`run_pipeline`): if `ffmpeg` is available, the audio is converted to mono 16kHz WAV. `faster-whisper` produces segments with timestamps + confidence. `pyannote.audio` adds speaker labels (if `HF_TOKEN` is set). Segments are aligned by time-overlap and persisted to `TranscriptSegment`. The meeting transitions to `READY`.
3. **Summarize** (Phase 4 hook): the meeting's transcript + summary are sent to the local Ollama LLM in JSON mode. The response is parsed, validated, and persisted on `Summary`. On JSON parse failure, the system retries up to 2 times and finally writes a row with `needs_manual_review=true`.
4. **Extract action items** (Phase 5 hook): the transcript is sent to Ollama again to extract `(task, owner_name, due_text)` triples. The owner's name is fuzzy-matched against the `User` table; the due date is parsed by `services/deadlines.py` (NL phrase → ISO date). Each item is persisted on `ActionItem` with `status=OPEN`.
5. **Per-assignee email** (Phase 2 + 5 hook): for every action item with a resolved `owner_id`, a personalized email is dispatched to that user's email. SMTP failures are isolated per-recipient.
6. **Jira push** (Phase 6 hook): if `JIRA_AUTO_PUSH=true`, each `OPEN` action item is pushed to Jira as an issue. The returned `jira_key` / `jira_url` are stored on `JiraLink`. Per-item failures are isolated; the meeting stays `READY`.
7. **Embed** (Phase 7 hook): the transcript is chunked (consecutive same-speaker segments, ≤ 400 tokens, sentence-boundary split on overflow), the summary's `decisions[]` / `next_steps[]` become one chunk each, and the executive summary becomes a single `SUMMARY` chunk. Each chunk is embedded with `sentence-transformers` and stored in `embedding_chunks` + the ChromaDB `meetings` collection. The vector id is the chunk's UUID.
8. **Search / Chat** (Phase 7): `/api/search` and `/api/chat` embed the query with the same model, query ChromaDB, and return the top-k chunks. Search falls back to a SQL `ILIKE` title match on ChromaDB failure. Chat falls back to the spec-mandated "I don't have enough information…" answer when no chunks are above the similarity threshold.

### Integration map (Phase 3, 6)

- **Zoom / Microsoft Teams / Google Meet** (Phase 3): webhook receivers at `/api/webhooks/{zoom,teams,google_meet}` import new recordings when the platform signals `recording.completed`. APScheduler polls each platform on a configurable interval for missed recordings. All three are gated on credentials — absent creds → `503 *_NOT_CONFIGURED` and a `SKIPPED` JobRun.
- **Jira** (Phase 6): `POST /api/meetings/{id}/jira/push` creates issues via the Jira Cloud REST API v3. The push is auto-invoked by the pipeline if `JIRA_AUTO_PUSH=true`.

---

## Quickstart (Windows / Docker)

This is the fastest path to a running app on a fresh machine.

```powershell
# 1. Clone the repo and enter the project directory
git clone <repo-url>
cd ai-meeting-assistant

# 2. Copy the env example and edit credentials
copy .env.example .env
#   - Set HF_TOKEN for pyannote diarization (optional)
#   - Set OLLAMA_BASE_URL if Ollama is not on localhost:11434
#   - Set JIRA_* / ZOOM_* / TEAMS_* / GOOGLE_* for integrations (optional)

# 3. Build and start the stack
docker compose up --build
```

Once the build finishes, open:

- **Frontend:** <http://localhost:5173>
- **Backend API:** <http://localhost:8000>
- **OpenAPI docs:** <http://localhost:8000/docs>
- **Postgres:** `localhost:5432` (user/pass: `ama` / `ama`)

> **Note:** the `backend` service runs `alembic upgrade head` on every start, so the schema is always in sync with the code.

### Starting the optional local services

The Docker stack does NOT bundle Ollama, Whisper, or the per-assignee SMTP server. You need to start them on the host before the full pipeline will reach `READY`:

```powershell
# Ollama (downloads the model on first run; ~4 GB)
#   Windows: download from https://ollama.com/download
ollama serve
ollama pull llama3:8b

# Whisper model: the backend downloads `base` on first transcription.
#   (HuggingFace token is required for the diarization step; get one at
#    https://huggingface.co/settings/tokens, accept the pyannote
#    terms at https://huggingface.co/pyannote/speaker-diarization-3.1,
#    and set HF_TOKEN in .env.)

# MailHog (local SMTP for per-assignee email; optional)
docker run --rm -d -p 1025:1025 -p 8025:8025 --name mailhog mailhog/mailhog
```

---

## Quickstart (local dev)

If you'd rather run the backend on your laptop without Docker:

### Backend

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Use a local Postgres or SQLite for a quick spin:
$env:DATABASE_URL = "sqlite+aiosqlite:///./local.db"
$env:STORAGE_DIR = "../storage"

alembic upgrade head
uvicorn app.main:app --reload
```

The backend listens on `http://localhost:8000`.

### Frontend

```powershell
cd frontend
npm install
npm run dev
```

Vite serves the SPA on `http://localhost:5173` and proxies `/api/*` to the backend on `:8000`.

---

## Environment variables

All env vars are documented in `.env.example`. The full list, grouped by section:

### Core (Phase 1)

| Var | Default | Description |
|-----|---------|-------------|
| `DATABASE_URL` | `sqlite+aiosqlite:///./local.db` | Async SQLAlchemy URL (SQLite by default; local-first) |
| `STORAGE_DIR` | `./storage` | Where recordings, processed audio, and emails are stored |
| `WHISPER_MODEL` | `base` | `faster-whisper` model size (`tiny`, `base`, `small`, `medium`, `large-v3`) |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `WHISPER_LANGUAGE` | `en` | Pin the transcription language (prevents script hallucination from auto-detect misfires on noisy audio). Set empty for auto-detect |
| `WHISPER_COMPUTE_TYPE` | `int8` | CTranslate2 quantization (`int8` is ~2-4x faster on CPU) |
| `WHISPER_CPU_THREADS` | `0` | CTranslate2 threads (0 = all cores) |
| `WHISPER_LOCAL_FILES_ONLY` | `true` | Skip the HF-hub network check on model load (cached model → ~1s load) |
| `WHISPER_WORD_TIMESTAMPS` | `false` | Word-level timestamps (roughly halves CPU transcription speed; off by default) |
| `TRANSCRIPTION_WORKERS` | `0` | Parallel transcription workers (0 = auto: `min(4, cores/2)`; each chunk gets its own model instance) |
| `TRANSCRIPTION_PARALLEL_MIN_SECONDS` | `180` | Audio longer than this is transcribed in parallel chunks |
| `DIARIZATION_MAX_WAIT` | `600` | Fast-mode cap (s) for pyannote diarization; on expiry the meeting falls back to synthetic speaker labels. Set `0` to wait the full `DIARIZATION_TIMEOUT` |
| `DIARIZATION_PIPELINE` | `pyannote/speaker-diarization-3.1` | Diarization model. `pyannote/speaker-diarization-community-1` (VBx + PLDA + overlap-excluded embeddings, needs pyannote.audio 4.x) is available and is the most accurate when you also force the speaker count |
| `DIARIZATION_MIN_SPEAKERS` / `DIARIZATION_MAX_SPEAKERS` | `2` / `8` | Speaker-count bounds passed to pyannote's clustering. Setting BOTH to the same value N forces exactly N clusters — the most reliable way to recover every speaker (e.g. `6`/`6` for a 6-person meeting), especially on audio with similar voices or the community-1/VBx pipeline |
| `DIARIZATION_CLUSTER_THRESHOLD` | `0.65` | Agglomerative-clustering distance threshold. Lower than the model's ~0.72 default so similar meeting voices split into separate speakers. On very clean 1-2 speaker audio it can over-split; set `0` to restore the model default |
| `HF_TOKEN` | _empty_ | HuggingFace token for pyannote diarization (required for multi-speaker) |
| `GROQ_API_KEY` | _empty_ | **Optional** — when set, transcription uses Groq's Whisper endpoint (~200x realtime; long audio is chunked client-side). Falls back to local faster-whisper on any error |
| `GROQ_MODEL` | `whisper-large-v3-turbo` | Groq Whisper model id |
| `GROQ_CHUNK_MINUTES` | `10` | Chunk duration (min) per Groq upload request |
| `GROQ_MAX_PARALLEL_REQUESTS` | `4` | Max simultaneous Groq uploads (free tier allows 20 RPM) |
| `ENABLE_DIARIZATION` | `true` | Toggle pyannote (set to `false` for single-speaker) |
| `SMTP_HOST` | `localhost` | SMTP server for per-assignee email |
| `SMTP_PORT` | `1025` | SMTP port |
| `SMTP_USER` | _empty_ | SMTP auth (optional) |
| `SMTP_PASSWORD` | _empty_ | SMTP auth (optional) |
| `SMTP_FROM` | `ama@example.com` | "From" address on outgoing emails |
| `CORS_ORIGINS` | `http://localhost:5173` | Comma-separated allowed origins |
| `ADMIN_USERNAME` | `admin` | Admin login username (env var; never sent to the frontend) |
| `ADMIN_PASSWORD` | _(empty)_ | Admin login password; empty disables the login gate |
| `SECRET_KEY` | `dev-insecure-change-me` | HMAC secret used to sign session cookies |
| `SESSION_COOKIE_SECURE` | `false` | Set `true` when serving behind HTTPS |

| `CHROMA_PERSIST_DIR` | `./storage/chroma` | ChromaDB persistence path |
| `MAX_UPLOAD_MB` | `500` | Upload size cap (MB) |
| `DISABLE_AUTOPIPELINE` | `false` | Disable the auto-pipeline (tests only) |

### LLM (Phase 4 / 5)

| Var | Default | Description |
|-----|---------|-------------|
| `LLM_PROVIDER` | `gemini` | `gemini` (cloud, fast, requires `GEMINI_API_KEY`) or `ollama` (local) |
| `GEMINI_API_KEY` | _empty_ | Google AI Studio key for the Gemini provider |
| `GEMINI_MODEL` | `gemini-3.5-flash` | Gemini model id |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Gemini REST base URL |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama HTTP API base URL |
| `OLLAMA_MODEL` | `llama3:8b` | Ollama model name (must be `ollama pull`-ed first) |
| `LLM_TEMPERATURE` | `0.2` | LLM sampling temperature |
| `LLM_MAX_RETRIES` | `2` | Max retries on malformed JSON output |
| `ENABLE_SUMMARY_PIPELINE` | `true` | Auto-summarize after the meeting reaches `READY` |
| `ENABLE_ACTION_ITEM_PIPELINE` | `true` | Auto-extract action items after the summary is generated |

### Embeddings (Phase 7)

| Var | Default | Description |
|-----|---------|-------------|
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Sentence-transformers model id (downloaded on first use) |
| `EMBEDDING_DEVICE` | `cpu` | `cpu` or `cuda` |
| `ENABLE_EMBEDDINGS_PIPELINE` | `true` | Auto-embed after the summary is generated |
| `CHAT_SIMILARITY_THRESHOLD` | `0.3` | Below this score, the chat route returns the fallback answer |

### Email (Phase 2)

| Var | Default | Description |
|-----|---------|-------------|
| `EMAIL_PER_ASSIGNEE` | `true` | Send one email per assigned action item |
| `EMAIL_FALLBACK_TO_DISK` | `true` | Fall back to writing `.eml` to `storage/emails/` when SMTP is unavailable |

### Jira (Phase 6)

| Var | Default | Description |
|-----|---------|-------------|
| `JIRA_AUTO_PUSH` | `false` | When true, the pipeline auto-pushes `OPEN` action items to Jira after extraction |
| `JIRA_BASE_URL` | _empty_ | Jira Cloud instance URL, e.g. `https://acme.atlassian.net` |
| `JIRA_USER_EMAIL` | _empty_ | Bot user's email (used for Basic auth) |
| `JIRA_API_TOKEN` | _empty_ | Atlassian API token |
| `JIRA_PROJECT_KEY` | `MEET` | Jira project that receives new issues |

### Zoom (Phase 3)

| Var | Default | Description |
|-----|---------|-------------|
| `ZOOM_AUTO_IMPORT` | `false` | Enable the poller to auto-import new recordings |
| `ZOOM_POLL_INTERVAL_MIN` | `15` | How often the poller runs (minutes) |
| `ZOOM_ACCOUNT_ID` | _empty_ | Server-to-Server OAuth account id |
| `ZOOM_CLIENT_ID` | _empty_ | OAuth client id |
| `ZOOM_CLIENT_SECRET` | _empty_ | OAuth client secret |
| `ZOOM_WEBHOOK_SECRET` | _empty_ | Webhook signature secret (validates `x-zm-signature`) |

### Microsoft Teams (Phase 3)

| Var | Default | Description |
|-----|---------|-------------|
| `TEAMS_AUTO_IMPORT` | `false` | Enable the poller to auto-import new recordings |
| `TEAMS_POLL_INTERVAL_MIN` | `15` | How often the poller runs (minutes) |
| `TENANT_ID` | _empty_ | Microsoft Entra tenant id |
| `TEAMS_CLIENT_ID` | _empty_ | Client credentials client id |
| `TEAMS_CLIENT_SECRET` | _empty_ | Client credentials client secret (also used as webhook `clientState`) |

### Google Meet (Phase 3)

| Var | Default | Description |
|-----|---------|-------------|
| `GOOGLE_MEET_AUTO_IMPORT` | `false` | Enable the poller to auto-import new recordings |
| `GOOGLE_MEET_POLL_INTERVAL_MIN` | `15` | How often the poller runs (minutes) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | _empty_ | Path to a service-account JSON file |
| `GOOGLE_OAUTH_REFRESH_TOKEN` | _empty_ | OAuth refresh token (alternative to service account) |
| `GOOGLE_CLIENT_ID` | _empty_ | OAuth client id (used with refresh token) |
| `GOOGLE_CLIENT_SECRET` | _empty_ | OAuth client secret (used with refresh token) |
| `GOOGLE_WEBHOOK_SECRET` | _empty_ | Webhook channel token (validates `X-Goog-Channel-Token`) |

---

## Performance (turbo mode)

On a CPU-only 4-core laptop (i5-8350U), the pipeline now processes a
**42-minute recording in ~4 minutes** (was ~25 minutes). The speed-ups,
measured end-to-end on real audio:

| Fix | Effect (42.7-min audio, CPU) |
|-----|------------------------------|
| `WHISPER_LOCAL_FILES_ONLY=true` | model load 140s → ~1s |
| `WHISPER_WORD_TIMESTAMPS=false` | transcription ~2x faster (confidence kept via log-probability) |
| `TRANSCRIPTION_WORKERS=4` (parallel chunks) | transcription 21 min → ~3 min (14x realtime) |
| `DIARIZATION_MAX_WAIT=600` (adaptive time-box) | no more 30-min wait for CPU pyannote; long meetings fall back to smart turn-taking labels |
| Gemini LLM (cloud) | summary + action items in ~10-20s each |

**Expected end-to-end processing times (CPU-only laptop, Whisper `base` int8):**

| Audio length | Time to READY (transcript + speakers) | Time fully processed (summary + actions) |
|--------------|---------------------------------------|------------------------------------------|
| 15 min | ~2 min | ~2.5 min |
| 30 min | ~3 min | ~3.5 min |
| 42 min | ~4 min | ~4.5 min |
| 60 min (1 hr) | ~5-6 min | ~6-7 min |
| 90 min | ~7-8 min | ~8-9 min |

> Times scale roughly linearly with audio length; transcription runs at
> ~12-14x realtime on 4 cores. With `GROQ_API_KEY` set, transcription
> drops to under a minute for any length (chunked to the 25MB free-tier
> request cap).

**Speaker labels:** CPU pyannote diarization runs at ~0.6x realtime and
cannot finish long recordings inside the fast budget, so meetings longer
than ~2 minutes use the built-in turn-taking heuristic labels
(`SPEAKER_00/01/02`, driven by pauses and 45s blocks). Set
`DIARIZATION_MAX_WAIT=1800` (or `0`) to wait for real pyannote labels on
short recordings.

---

## Running tests

### Backend

```powershell
cd backend
pytest
```

The test suite uses SQLite-in-memory via an autouse fixture, so it runs without Postgres / Ollama / ChromaDB / Whisper. LLM / integration tests either use `httpx.MockTransport` (for outbound HTTP) or are marked `xfail` when the external service is not available (see `test_e2e_pipeline.py`).

### Frontend

```powershell
cd frontend
npm run lint
npm run build
```

There is no Vitest suite today; the frontend is exercised via the backend integration tests + manual smoke testing.

### End-to-end

```powershell
cd backend
pytest tests/test_e2e_pipeline.py -v
```

Generates `docs/e2e-report.md` with one row per pipeline step (OK / SKIPPED / FAILED). Marked `xfail(strict=False)` so missing services do not fail the build.

### Linting

```powershell
cd backend && ruff check app/ tests/
cd frontend && npm run lint
```

---

## Services

| Service | How to start | Required? | Notes |
|---------|--------------|-----------|-------|
| **Postgres 15** | `docker compose up` (bundled) or local install | **Yes** | The schema is created via Alembic on first start |
| **ChromaDB** | bundled in `chromadb/chromadb` Docker image (see `docker-compose.yml`) | **Yes** | Persistent under `storage/chroma/` |
| **Ollama** | `ollama serve` (host) | Optional (but needed for LLM features) | `ollama pull llama3:8b` before first use |
| **Whisper** | bundled in the `backend` Docker image (faster-whisper) | Optional (but needed for transcription) | Model downloads on first use (~150 MB for `base`) |
| **MailHog / SMTP** | `docker run mailhog/mailhog` or any SMTP server | Optional (but needed for per-assignee email) | Without SMTP, emails fall back to `.eml` on disk |
| **Jira** | cloud (Atlassian) | Optional | Configured via env vars; `JIRA_AUTO_PUSH=false` by default |
| **Zoom / Teams / Google Meet** | cloud (Zoom, Microsoft, Google) | Optional | Each gated on its own env vars |

### Running each service

#### Postgres + ChromaDB + Backend + Frontend (Docker)

```bash
docker compose up --build
```

The compose file brings up:
- `db` — Postgres 15
- `backend` — FastAPI on `:8000`
- `frontend` — Vite build served by nginx on `:5173`

#### Backend only (local dev)

```bash
cd backend
pip install -e ".[dev]"
export DATABASE_URL="sqlite+aiosqlite:///./local.db"
alembic upgrade head
uvicorn app.main:app --reload
```

#### Frontend only (local dev)

```bash
cd frontend
npm install
npm run dev
```

#### Ollama (local LLM)

```bash
# Linux / macOS
curl -fsSL https://ollama.com/install.sh | sh
ollama serve
ollama pull llama3:8b

# Windows: download from https://ollama.com/download
```

#### MailHog (local SMTP for dev)

```bash
docker run --rm -d -p 1025:1025 -p 8025:8025 --name mailhog mailhog/mailhog
```

Then open <http://localhost:8025> to see the captured emails.

---

## Known limitations

- **Requires an LLM for summary / action items / chat.** The default `gemini` provider needs a valid `GEMINI_API_KEY`; with `LLM_PROVIDER=ollama` a local Ollama must be running. When the LLM is unavailable the endpoints return `503`, but the search and meeting-list endpoints still work.
- **Requires ChromaDB.** The Docker compose bundle includes a ChromaDB service; local dev must have one running on `localhost:8000` (or configure `CHROMA_PERSIST_DIR`). Without it, the search falls back to PostgreSQL `ILIKE` (parity with Phase 1).
- **Whisper model download on first use.** The `base` model is ~150 MB. Set `WHISPER_MODEL=tiny` for a faster first-time experience; set `WHISPER_MODEL=large-v3` for the best accuracy.
- **HF_TOKEN required for diarization.** The `pyannote/speaker-diarization-3.1` model is gated on HuggingFace. Without a token (or when `DIARIZATION_MAX_WAIT` expires first), the meeting is processed with synthetic turn-taking speaker labels (`SPEAKER_00/01/02`).
- **Postgres is bundled in `docker-compose.yml`, but the compose file does NOT bundle Ollama, Whisper (the model), or an SMTP server.** The LLM and email integrations expect those services to be running on the host (or in another container that the backend can reach).
- **No live transcription.** The pipeline processes the recording after the meeting ends. Real-time transcription is explicitly out of scope (see `spec/spec.md` §1.3).
- **No per-user authentication.** The "User" table exists for assignee resolution and per-recipient email routing, not for login. Multi-tenant isolation is out of scope.
- **No mobile native apps.** The frontend is a responsive SPA (works on phones, but no native app).
- **No cloud deployment manifests.** The project is local-first; deploying to AWS / GCP / Azure would require custom infrastructure (no `terraform/` or `cloudformation/` is bundled).
- **Jira service-account JWT signing uses HS256.** Production deployments with a real RSA private key should swap to `cryptography` / `PyJWT` RS256. See `spec/implementation.md` Phase 3 deviation #2.

---

## Project layout

```
ai-meeting-assistant/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI app + lifespan
│   │   ├── config.py                # pydantic-settings
│   │   ├── db.py                    # async SQLAlchemy
│   │   ├── models/                  # SQLAlchemy models
│   │   ├── schemas/                 # Pydantic request/response
│   │   ├── api/
│   │   │   └── routes/              # FastAPI routers (one per feature)
│   │   ├── services/                # business logic
│   │   │   ├── storage.py
│   │   │   ├── transcribe.py
│   │   │   ├── diarize.py
│   │   │   ├── emailer.py
│   │   │   ├── search.py
│   │   │   ├── job_registry.py
│   │   │   ├── chroma.py            # Phase 7 (ChromaDB wrapper, async)
│   │   │   ├── deadlines.py         # Phase 2 (NL deadline parser)
│   │   │   ├── notifications.py     # Phase 2 (per-assignee email)
│   │   │   ├── llm.py               # Phase 4 (Ollama client)
│   │   │   ├── summarize.py         # Phase 4 (summary extractor)
│   │   │   ├── action_items.py      # Phase 5 (action-item extractor)
│   │   │   ├── owner_match.py       # Phase 5 (fuzzy match)
│   │   │   ├── jira.py              # Phase 6 (Jira REST client)
│   │   │   ├── embeddings.py        # Phase 7 (chunking + embed)
│   │   │   ├── rag.py               # Phase 7 (retrieval + chat)
│   │   │   └── integrations/        # Phase 3 (zoom, teams, google_meet)
│   │   ├── scheduler.py             # APScheduler registration
│   │   └── pipeline.py              # full-chain orchestration
│   ├── alembic/                     # migrations (0001 … 0007)
│   ├── tests/                       # 425+ tests
│   ├── pyproject.toml
│   └── Dockerfile
├── frontend/
│   ├── src/
│   │   ├── pages/                   # Dashboard, NewMeeting, MeetingDetail, …
│   │   ├── components/              # AudioPlayer, TranscriptList, …
│   │   ├── api/                     # typed Axios client
│   │   ├── App.tsx                  # routes + nav + footer
│   │   └── types.ts
│   ├── package.json
│   ├── nginx.conf
│   └── Dockerfile
├── storage/                         # gitignored runtime data
├── scripts/                         # podman helper scripts (optional)
├── docker-compose.yml
├── .env.example
├── README.md
├── PROGRESS.md
└── docs/
    ├── spec.md                      # requirements (v2)
    ├── implementation.md            # builder's traceability log
    ├── test-report.md               # tester's per-FR results
    ├── critique.md                  # critic's findings
    ├── verification.md              # verifier's pass/fail
    └── e2e-report.md                # Phase 8 end-to-end pipeline report (generated)
```

---

## License

This project is provided as-is for educational purposes. See `LICENSE` if present.
