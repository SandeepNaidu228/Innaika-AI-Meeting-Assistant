# AI Meeting Assistant — Demo & Explanation Guide

> This guide explains **every part** of the project (tech stack, database, API,
> models, pipeline, integrations, config, testing) so you can confidently
> explain it to your team lead and demo it live.
>
> It was written from the **actual code** in this repo (not just the README),
> so it also covers the newer features the README doesn't mention yet:
> live meetings, Gemini LLM, Groq cloud transcription, auto-resume, auto-finalize.

---

## 1. One-line summary (your opening line)

> **"AI Meeting Assistant is a full-stack, local-first web application that
> automates the entire meeting lifecycle: it records/ingests meetings, transcribes
> them with speaker identification, summarizes them with an LLM, extracts action
> items, emails the assignees, optionally pushes tickets to Jira, and lets you
> chat with all your past meetings using RAG."**

### Elevator pitch (30 seconds)

- You upload (or record in the browser, or import from Zoom/Teams/Meet) an audio/video recording.
- The backend transcribes it with **Whisper** and identifies who said what (**pyannote speaker diarization**).
- An **LLM** (Gemini by default, or local Llama3 via Ollama) writes a structured summary and extracts action items with owners and due dates.
- Each assignee gets a personalized **email**; action items can be **auto-pushed to Jira**.
- Everything is **embedded into a vector database (ChromaDB)**, so you can **search** past meetings and **chat with the AI** about them — with citations back to the exact moment in the transcript.
- "Local-first" = transcription, diarization, LLM, and vector search can all run on your own machine. Data only leaves your machine if you configure SMTP/Jira/Zoom/etc.

---

## 2. Tech stack (the "what did you use" answers)

### Backend — Python

| Technology | What it's used for | File(s) |
|---|---|---|
| **FastAPI** | Async web framework — all REST endpoints, OpenAPI docs (`/docs`), validation | `backend/app/main.py`, `backend/app/api/routes/*` |
| **SQLAlchemy 2.x (async)** | ORM — maps Python classes to database tables, async engine/sessions | `backend/app/models/*`, `backend/app/db.py` |
| **Alembic** | Database migrations — version-controlled schema changes (11 migrations) | `backend/alembic/versions/` |
| **PostgreSQL 15** (prod) / **SQLite** (dev) | Primary relational database. Works with both via the same ORM code | `docker-compose.yml`, `DATABASE_URL` |
| **Pydantic v2 + pydantic-settings** | Request/response schemas + reading config from env vars | `backend/app/schemas/*`, `backend/app/config.py` |
| **faster-whisper** | Speech-to-text (OpenAI Whisper models via CTranslate2 — fast CPU inference) | `backend/app/services/transcribe.py` |
| **pyannote.audio 3.1** | Speaker diarization — "who spoke when" | `backend/app/services/diarize.py` |
| **Ollama (Llama3:8b)** | Optional **local** LLM for summaries/action items/chat | `backend/app/services/llm.py` |
| **Google Gemini** | **Default** cloud LLM provider (faster than local Ollama) | `backend/app/services/llm.py`, `config.py` |
| **sentence-transformers** (all-MiniLM-L6-v2) | Converts text chunks into 384-dim vectors (embeddings) | `backend/app/services/embeddings.py` |
| **ChromaDB** | Vector database for semantic search + RAG chat | `backend/app/services/chroma.py`, `rag.py` |
| **httpx** | Async HTTP client for all outbound API calls (Ollama, Gemini, Jira, Zoom, Teams, Google) | services |
| **APScheduler** | Background polling jobs (Zoom/Teams/Meet pollers, auto-finalize retry) | `backend/app/scheduler.py` |
| **Groq API** (optional) | Cloud Whisper transcription (~200x realtime) — auto-fallback to local | `backend/app/services/transcribe.py` |
| **aiofiles / python-multipart** | Async file uploads | upload routes |
| **Ruff** | Python linter | `pyproject.toml` |
| **Pytest + pytest-asyncio** | 425+ tests | `backend/tests/` |

### Frontend — TypeScript

| Technology | What it's used for |
|---|---|
| **React 18** | UI framework (component-based SPA) |
| **Vite 5** | Build tool + dev server (fast HMR) |
| **TypeScript** | Typed JavaScript — shared types in `src/types.ts` mirror the API schemas |
| **react-router-dom** | Client-side routing (8 pages) |
| **Axios** | Typed HTTP client for the backend API (`src/api/*`) |
| **framer-motion** | Page/sidebar animations |
| **lucide-react** | Icons |
| **ESLint** | Linting (`npm run lint`) |

### Infrastructure

| Technology | What it's used for |
|---|---|
| **Docker Compose** | Runs 3 services: Postgres 15 (`db`), FastAPI (`backend`), nginx+Vite build (`frontend`) |
| **nginx** | Serves the built SPA and proxies `/api/*` to the backend |
| **ffmpeg** | Audio preprocessing (converts any input to mono 16 kHz WAV for Whisper) |
| **MailHog / SMTP** | Dev email capture (optional); emails also fall back to `.eml` files on disk |

---

## 3. Architecture — how the pieces fit together

```
+--------------------+
|  Browser (SPA)     |   React + Vite + TS
|  8 pages, dark UI  |
+---------+----------+
          |  /api/*  (proxied by Vite dev / nginx)
          v
+--------------------+        +------------------+        +------------------+
|   FastAPI backend  | ---->  | faster-whisper   |        |  pyannote.audio  |
|  (18 route modules)         |  speech-to-text  |        |  speaker diar.   |
+---------+----------+        +------------------+        +------------------+
          |
          |  SQLAlchemy (async)
          v
+--------------------+        +------------------+        +------------------+
|  PostgreSQL 15     |        |  ChromaDB        |        |  LLM provider    |
|  15 tables         |        |  vector store    |        |  Gemini (cloud)  |
|  (or SQLite dev)   |        |  (embeddings)    |        |  or Ollama/Llama3|
+--------------------+        +------------------+        +------------------+
          |
          |  Optional external services (all gated by env vars):
          v
  +-----------+  +-----------+  +-----------+  +-----------+  +-----------+
  | Jira REST |  | Zoom OAuth|  | Teams MS  |  | Google    |  | SMTP /    |
  | API v3    |  | + webhook |  | Graph     |  | Drive API |  | .eml      |
  +-----------+  +-----------+  +-----------+  +-----------+  +-----------+
```

### Key design points to mention

1. **Async everywhere** — FastAPI + SQLAlchemy async + asyncpg. Slow CPU work (Whisper, pyannote, ChromaDB) runs in worker threads so the API never blocks.
2. **Local-first** — Whisper, pyannote, Ollama, ChromaDB, and even Postgres can all run on the developer's machine. Cloud services are *optional add-ons*, not requirements.
3. **Graceful degradation (FR-22)** — every external service is optional. If credentials are missing, the app returns `503 *_NOT_CONFIGURED` and records a `SKIPPED` job run. The core (upload → transcribe → READY) always works.
4. **Everything is audited** — every pipeline step writes a `JobRun` row (type, status, timestamps, error). The UI shows live processing stages (`TRANSCRIBING → GENERATING_SUMMARY → …`).
5. **Per-item/per-recipient failure isolation** — one bad Jira push or one bad email address never breaks the rest.

---

## 4. The Pipeline — the heart of the demo

The pipeline is a chain of **non-fatal hooks**. A failure in any stage is logged but never destroys the meeting — the transcript remains usable.

```
Upload / Browser record / Zoom / Teams / Meet
        │
        ▼
Meeting row created (status = UPLOADED)      ← POST /api/meetings
        │
        ▼
run_pipeline() → status = PROCESSING
        │
        ▼  1. ffmpeg → mono 16 kHz WAV
        ▼  2. faster-whisper → segments (timestamps + confidence)
        ▼  3. pyannote diarization → speaker labels (parallel with #2, time-boxed)
        ▼  4. merge by time-overlap → TranscriptSegment rows
        ▼  5. status = READY  (+ language, duration)
        │
        ▼  POST-READY hooks (each guarded by status == READY + a kill-switch flag):
        │
        ├─ 6. SUMMARIZE     — LLM writes executive summary + key points + decisions
        │                      + risks + next steps (JSON mode, 2 retries,
        │                      needs_manual_review fallback)
        ├─ 7. ACTION ITEMS  — LLM extracts (task, owner, due-date) triples
        │                      → fuzzy-match owner to User table
        │                      → parse due date from natural language
        │                      → send per-assignee emails
        ├─ 8. JIRA (opt)    — push OPEN items to Jira Cloud, per-item isolation
        ├─ 9. EMBEDDINGS    — chunk transcript + summary → vectors → ChromaDB
        ├─10. EMAIL (opt)   — send the full meeting digest to participants
        │
        ▼
[Meeting READY — searchable + chat-ready]
```

### Fancy extras you can brag about

- **Parallel transcription + diarization** — they run concurrently in threads, so wall-clock = max(transcribe, diarize), not the sum.
- **Adaptive diarization budget** — pyannote on CPU is slow (~0.6x realtime), so the pipeline gives it a smart time-box (default 240 s) and falls back to *synthetic turn-taking speaker labels* (pause-based + 45 s rotation heuristic) so long meetings still reach READY in minutes with sensible SPEAKER_00/01/02 labels.
- **Turbo transcription** — parallel chunking (4 workers), int8 quantization, cached model load (~1 s vs 140 s). A 42-minute recording processes in ~4 minutes on a 4-core laptop. With `GROQ_API_KEY` set, any recording transcribes in under a minute.
- **Auto-resume on restart** — meetings stuck in PROCESSING after a crash are auto-marked FAILED and **resumed** on startup; stages whose outputs already exist (transcript, summary) are skipped. No manual "Reprocess" needed.
- **Auto-finalize scheduler** — if Ollama/Gemini was down when the meeting finished, a scheduler job retries summaries/action items every few minutes (with a cooldown) so outputs appear automatically.
- **Re-embed on transcript edit** — editing a segment re-indexes that meeting into ChromaDB (protected by a per-meeting `asyncio.Lock` against concurrent races).
- **Index self-heal on startup** — if ChromaDB drifts from the DB (e.g. a wipe), the app detects it and rebuilds the index in the background.

---

## 5. Database — 15 tables

All primary keys are UUID strings (v4). Everything is normalized with proper
foreign keys, cascades, and enums.

| Table | Purpose | Key columns |
|---|---|---|
| **meetings** | The core entity — one row per meeting/recording | title, status (UPLOADED/PROCESSING/READY/FAILED/EMAILED), source, storage_path, language, duration, `processing_stage` (live UI progress), external_source (LOCAL/ZOOM/TEAMS/GOOGLE_MEET), external_recording_id |
| **participants** | People on a meeting | name, email, role (ATTENDEE/ORGANIZER/MANAGER/PROJECT_LEAD) |
| **transcript_segments** | Each spoken utterance | speaker_label (SPEAKER_00…), speaker_name, start_time, end_time, text, confidence |
| **speaker_mappings** | Map a speaker label → a participant | speaker_label, participant_id |
| **users** | Team members (for assignee resolution + emails, NOT login) | name, email (unique), role |
| **action_items** | Tasks extracted from the meeting | task, owner_id → users, owner_name_raw, due_date, due_date_source (LLM/NL_PARSER/MANUAL), status (OPEN/DONE/CANCELLED), confidence, source_text |
| **summaries** | LLM output (1 per meeting, unique) | executive_summary, key_points, decisions, risks, next_steps (JSON), model, needs_manual_review |
| **jira_links** | 1:1 link action item → Jira issue | jira_key, jira_url, error_message |
| **notifications** | Per-assignee email audit | recipient_email, kind (SUMMARY/ACTION_ITEM_ASSIGNED/JIRA_CREATED), status (QUEUED/SENT/FAILED/SKIPPED) |
| **job_runs** | Pipeline audit trail | job_type (TRANSCRIBE/DIARIZE/SUMMARIZE/EXTRACT_ACTIONS/JIRA/EMBED/EMAIL/…_POLL), status, error_message |
| **embedding_chunks** | Chunks + metadata for RAG | text, vector_id, source_type (TRANSCRIPT/SUMMARY/DECISION/ACTION_ITEM), speaker, start/end time |
| **live_meetings** | Simulated real platform meetings (Dashboard buttons) | platform, meeting_number, topic, host_name, status (ACTIVE/ENDED/UPLOADED) |
| **live_participants** | Participants of a live meeting | display_name, participant_id, participant_link, email |

*(Plus the base `alembic_version` bookkeeping table.)*

**Schema evolution:** 11 Alembic migrations (0001_initial → 0011), one per phase.
The Docker image runs `alembic upgrade head` on start; local dev also auto-runs
it + a self-heal for a missing `processing_stage` column.

---

## 6. API — 40+ endpoints under `/api`

All responses/errors follow a spec'd envelope: `{"error": {"code", "message", "details"}}`.
Interactive docs at **`http://localhost:8000/docs`** (Swagger UI) — great demo prop.

| Group | Endpoints (method + path) |
|---|---|
| **Meetings** | `POST /api/meetings` (upload multipart), `GET /api/meetings?q&limit&offset`, `GET /api/meetings/{id}`, `DELETE`, `GET /api/meetings/{id}/transcript`, `GET /api/meetings/{id}/audio` (HTTP Range streaming), `POST /api/meetings/{id}/reprocess?cancel=true` |
| **Browser recording** | `POST /api/meetings/recording/start`, `POST /api/meetings/recording/{id}/stop` |
| **Participants** | `GET/POST /api/meetings/{id}/participants`, `DELETE .../{pid}` |
| **Speakers** | `GET /api/meetings/{id}/speakers`, `PUT .../speakers/{label}` (map label→person), `PUT` bulk |
| **Transcript edit** | `PATCH /api/meetings/{id}/segments/{segment_id}` (re-triggers embeddings) |
| **Summary** | `GET /api/meetings/{id}/summary`, `POST .../summary/regenerate` |
| **Action items** | `GET/POST /api/meetings/{id}/action-items`, `PATCH .../{item_id}` |
| **Jira** | `POST /api/meetings/{id}/jira/push`, `GET /api/meetings/{id}/jira/links` |
| **Email** | `POST /api/meetings/{id}/email` |
| **Search** | `GET /api/search?q=&meeting_id=` (ChromaDB-first, ILIKE fallback) |
| **Chat (RAG)** | `POST /api/chat` → `{answer, citations[]}` |
| **Users** | `GET/POST /api/users`, `GET/PATCH/DELETE /api/users/{id}` |
| **Notifications** | `GET /api/notifications`, `GET /api/notifications/{id}` |
| **Integrations** | `GET/POST /api/integrations/{zoom,teams,google_meet}/recordings`, `.../import`, `.../status` |
| **Webhooks** | `POST /api/webhooks/{zoom,teams,google_meet}` (signature-validated) |
| **Live meetings** | `POST /api/live-meetings/start`, `GET /api/live-meetings`, `.../{id}`, `.../{id}/participants`, `.../{id}/end`, `.../{id}/upload`, `.../{id}/fetch-participants` |
| **Health/Jobs** | `GET /api/health` (shows every integration's availability), `GET /api/jobs/{meeting_id}` |

---

## 7. Integrations (all optional — the "graceful fallback" story)

| Integration | How it works | Required env vars |
|---|---|---|
| **Zoom** | Server-to-server OAuth + webhook (`x-zm-signature` HMAC validation) + APScheduler poller that imports new recordings | `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, `ZOOM_WEBHOOK_SECRET` |
| **Microsoft Teams** | Client-credentials OAuth + Microsoft Graph call records + webhook (`validationToken` + `clientState`) | `TENANT_ID`, `TEAMS_CLIENT_ID`, `TEAMS_CLIENT_SECRET` |
| **Google Meet** | Service-account JWT / OAuth refresh token + Google Drive "Meet Recordings/" folder + webhook (`X-Goog-Channel-Token`) | `GOOGLE_SERVICE_ACCOUNT_JSON` or OAuth trio |
| **Jira** | REST API v3, Basic auth (email + API token), ADF body shape, `POST /jira/push` per action item | `JIRA_BASE_URL`, `JIRA_USER_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY` |
| **Email** | SMTP for per-assignee emails + full digest; falls back to writing `.eml` files to `storage/emails/` when SMTP is down | `SMTP_HOST`, `SMTP_PORT`, … |
| **LLM** | **Gemini** (default, cloud) or **Ollama/Llama3** (local). JSON-mode output, retries on malformed JSON | `LLM_PROVIDER` + `GEMINI_API_KEY` **or** `OLLAMA_BASE_URL` |
| **Transcription** | Local faster-whisper (default) or **Groq** cloud Whisper (optional, ~200x realtime) | `GROQ_API_KEY` (optional) |

**"Detect ended meetings"** — the pollers also surface real platform meetings that
ended (from Graph/Zoom APIs) as *live meetings* on the dashboard, so users can
upload the recording manually and the app auto-links it to the real meeting.

---

## 8. Configuration — 60+ env vars

Everything is configurable through `.env` (read by pydantic-settings). Key ones:

- **Core:** `DATABASE_URL`, `STORAGE_DIR`, `WHISPER_MODEL`, `MAX_UPLOAD_MB`, `CORS_ORIGINS`
- **Transcription:** `WHISPER_MODEL/DEVICE/COMPUTE_TYPE`, `TRANSCRIPTION_WORKERS`, `GROQ_API_KEY`
- **Diarization:** `HF_TOKEN` (required for pyannote), `ENABLE_DIARIZATION`, `DIARIZATION_TIMEOUT`, `DIARIZATION_MAX_WAIT`
- **LLM:** `LLM_PROVIDER` (gemini|ollama), `GEMINI_API_KEY`, `OLLAMA_BASE_URL`, `LLM_TEMPERATURE`, `LLM_MAX_RETRIES`
- **Pipeline kill-switches:** `ENABLE_SUMMARY_PIPELINE`, `ENABLE_ACTION_ITEM_PIPELINE`, `ENABLE_EMBEDDINGS_PIPELINE`, `ENABLE_AUTO_FINALIZE`
- **Integrations:** `ZOOM_*`, `TEAMS_*`, `GOOGLE_*`, `JIRA_*`, `SMTP_*`
- **Embeddings/RAG:** `EMBEDDING_MODEL`, `CHAT_SIMILARITY_THRESHOLD`

---

## 9. Testing & quality (team leads love this)

- **425+ backend tests** (`pytest`), ~50 s, no external services needed — they use in-memory SQLite + `httpx.MockTransport` (mocked HTTP) + fixture-driven pipeline mocks.
- Tests are organized **by feature/phase**: `test_fr1_upload.py`, `test_deadlines.py`, `test_integrations_zoom.py`, `test_jira_client.py`, `test_embeddings.py`, `test_chat.py`, `test_resume_pipeline.py`, `test_live_meetings.py`, etc.
- **Lint:** `ruff` (backend) + ESLint (frontend), both clean.
- **Frontend build:** `tsc -b && vite build` — clean, ~115 modules.
- **End-to-end test** (`test_e2e_pipeline.py`) generates `docs/e2e-report.md`; it's marked `xfail(strict=False)` so CI stays green even when Ollama/ChromaDB/Whisper aren't installed.
- **SDD process:** the project shipped through 8 phases, each with builder → tester → critic → verifier loops; 22 functional requirements, 40 acceptance criteria — all met (see `REQUIREMENTS.md`).

---

## 10. Frontend — 8 pages

| Page | Route | What it shows |
|---|---|---|
| Dashboard | `/` | Meeting list, statuses, live processing stages, platform buttons (Zoom/Teams/Meet) to start a "live meeting" |
| New Meeting | `/meetings/new` | Upload file or record in-browser (MediaRecorder) |
| Meeting Detail | `/meetings/:id` | Player (Range streaming), transcript with speaker labels, summary panel, action items, participants, speaker mapping, Jira tab, notifications |
| Edit Speakers | `/meetings/:id/edit-speakers` | Map SPEAKER_00 → real participant names |
| Search | `/search` | Semantic search across meetings |
| AI Chat | `/chat` | RAG chat with clickable citations (meeting + timestamp + speaker) |
| Users | `/users` | Manage team members |
| Settings | `/settings` | Every integration with "Configured: yes/no" badge + Test connection |

---

## 11. Live demo script (what to click and what to say)

> Both servers are **already running** on this machine:
> - Frontend: **http://localhost:5173** · Backend API: **http://localhost:8000** · Swagger docs: **http://localhost:8000/docs**

### Demo flow (10–15 minutes)

1. **Open Swagger docs** (`/docs`) → "This is our self-documenting API — 40+ endpoints, every one testable right here."
2. **Open `/api/health`** → "Every service is reported live: DB ✓, Whisper ✓, diarization ✓, Gemini ✓, Chroma ✓, Jira ✓, Zoom ✓."
3. **Dashboard** → "Here are already-processed meetings." Click one → show the **transcript with speaker labels** and the audio player. Scroll to **Summary** panel (executive summary, key points, decisions, risks, next steps) → "This was generated automatically by Gemini."
4. **Action items tab** → "The LLM extracted these tasks, fuzzy-matched the owner to our Users table, parsed 'by Friday' style deadlines from natural language, and can push them to Jira."
5. **Search** → type a topic → "Semantic search over all meetings via embeddings in ChromaDB — results are chunks, not just keywords."
6. **AI Chat** → ask "What did we decide about X?" → show **answer + citations** (meeting, timestamp, speaker). "Click a citation and it jumps to the exact moment in the transcript."
7. **Upload flow (the big one):** New Meeting → upload a sample audio file (or record in-browser) → watch the status go `UPLOADED → PROCESSING (TRANSCRIBING → GENERATING_SUMMARY → …) → READY` live. "The whole pipeline — Whisper transcription, pyannote speaker ID, LLM summary, action items, embeddings, email — runs automatically."
8. **Job runs / audit:** show the `JobRun` list ("every step is audited") and `storage/emails/` (".eml fallback — email works even without an SMTP server").
9. **Settings page** → "Every integration is optional and health-checked; graceful fallback everywhere."

### Be ready for these questions

| Likely question | Your answer |
|---|---|
| "Why local-first?" | Privacy + cost: transcription/LLM/vectors can run on-device; cloud is opt-in via env vars. |
| "How fast?" | ~4 min for a 42-min recording on a 4-core CPU laptop; ~1 min with Groq; ~12–14x realtime transcription. |
| "What DB?" | PostgreSQL 15 in Docker, SQLite for dev — same async SQLAlchemy code, no changes needed. |
| "How do you handle failures?" | Every step is non-fatal and audited in `job_runs`; per-item/recipient isolation; auto-resume after restarts; auto-finalize retries LLM work; `.eml` fallback for email; ILIKE fallback for search. |
| "Is there auth?" | No login system — `users` table is for assignee resolution/emails, not auth (documented limitation). |
| "Live transcription?" | Out of scope — we process recordings after the meeting ends. |
| "How is this tested?" | 425+ unit/integration tests with mocked HTTP + in-memory SQLite; lint clean; e2e report generated. |

---

## 12. Known limitations (be honest, it builds trust)

1. **Requires an LLM** for summary/action items/chat (Gemini key or local Ollama). Search + meeting list still work without it.
2. **`HF_TOKEN` required for real speaker diarization**; without it (or on timeout) you get synthetic SPEAKER_00/01/02 labels.
3. **No per-user authentication** — single-user local-first app.
4. **No live transcription** — recordings are processed after the meeting.
5. **No cloud deployment manifests** — local-first by design.
6. Docker stack bundles Postgres/backend/frontend but **not** Ollama/Whisper-model/SMTP — those are host services.
7. Google Meet uses HS256 JWT (fine for dev; swap to RS256 with `cryptography` for production).

---

## 13. Quick cheat-sheet of "impressive things" to mention

- ✅ Full meeting lifecycle automation: record → transcribe → diarize → summarize → action items → email → Jira → RAG chat
- ✅ 15-table relational schema + 11 Alembic migrations
- ✅ 40+ endpoint REST API with Swagger docs + unified error envelope
- ✅ Dual LLM providers (Gemini cloud / Llama3 local) with JSON-mode + retry + fallback
- ✅ Dual transcription (faster-whisper local / Groq cloud) with auto-fallback
- ✅ RAG chat with timestamped, speaker-attributed citations
- ✅ Semantic search over meetings (ChromaDB) with keyword fallback
- ✅ Zoom/Teams/Meet integrations: OAuth + webhooks + polling, all gracefully optional
- ✅ Full audit trail per pipeline step (`job_runs`) + live progress stages in the UI
- ✅ 425+ tests, clean lint, e2e report, 8-phase SDD traceability
