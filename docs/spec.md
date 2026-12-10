# AI Meeting Assistant — Specification

> **Spec version:** v2 (Phase 1 verified PASS on 2026-07-16; this revision extends the spec with Phases 2–8 requirements).
> **What changed from v1:** FR-8 (summary), FR-9 (action items), FR-10 (Jira), FR-13 (chat) are promoted from "deferred stub" to "implement". New FR-15…FR-22 added for LLM, RAG, notifications, Zoom/Teams/Meet. New domain entities `User` and `Notification` added. Project layout extended with `services/llm.py`, `embeddings.py`, `rag.py`, `jira.py`, `notifications.py`, `integrations/`. Acceptance criteria for Phases 2–8 added at the end.

## 1. Project Overview

**AI Meeting Assistant** is a full-stack, local-first web application that automates the full meeting lifecycle: record or ingest meetings, transcribe with speaker identification, summarize and extract action items via a local LLM (Ollama / Llama3), email summaries to attendees, push action items to Jira, and provide RAG-based natural-language Q&A over the corpus of past meetings (ChromaDB).

### 1.1 Build Phases

The system is built in eight sequential phases. The first phase is **complete and verified** (see `spec/verification.md`); this spec revision covers the requirements for Phases 2–8.

| Phase | Scope | Status |
|------:|-------|--------|
| 1 | Foundation, repo, schema, skeleton APIs, upload, recording, Whisper transcription, pyannote diarization, speaker mapping, email (single-shot), keyword search, "deferred" stubs for LLM/RAG/Jira/Chat. | **DONE — PASS** (2026-07-16) |
| 2 | Natural-language deadline parsing + per-assignee email notifications (reuses & extends Phase 1 email logic). | In scope of this spec. |
| 3 | Zoom / Microsoft Teams / Google Meet integration hooks (webhook receivers + API pollers), gated on credentials. | In scope of this spec. |
| 4 | LLM summarization (Ollama / Llama3): executive summary, key points, decisions, risks, next steps, structured JSON with retry. Promotes FR-8 from stub to real. | In scope of this spec. |
| 5 | LLM action item extraction (task, owner, due date) reusing the Phase 2 NL deadline parser. Promotes FR-9. | In scope of this spec. |
| 6 | Jira push: create issues from action items, store the returned key/link. Promotes FR-10. | In scope of this spec. |
| 7 | RAG knowledge base: embedding pipeline (transcripts + summaries + decisions), ChromaDB storage, retrieval, grounded chat with clickable citations. Promotes FR-13 and upgrades FR-12 keyword search to semantic search. | In scope of this spec. |
| 8 | Frontend polish, end-to-end pipeline test, final README, packaging zip. | In scope of this spec. |

### 1.2 Goals
- Eliminate manual note-taking for recorded meetings.
- Provide accurate, timestamped, speaker-attributed transcripts.
- Auto-generate executive summaries, decision logs, and action item lists via local LLM.
- Send personalized emails to the right people (per assignee) with the right content (action items + Jira links + transcript link).
- Push action items to Jira automatically.
- Make every past meeting searchable in natural language, with answers that cite which meeting and which timestamp they came from.
- Provide a clean, responsive UI for upload, playback, transcript review, summary/action item review, chat, and integration settings.

### 1.3 Non-Goals
- Live, real-time transcription during a meeting. (Recording only; processing is post-meeting.)
- Cloud-hosted LLM APIs. Ollama runs locally.
- Calendar / event creation. We ingest recordings after the fact.
- Mobile native apps (responsive web only).
- Per-user authentication beyond a simple shared workspace (no per-user accounts in v1).

## 2. Tech Stack

| Layer            | Choice                                                                 |
|------------------|------------------------------------------------------------------------|
| Backend          | Python 3.11+, FastAPI, Uvicorn                                         |
| Speech-to-Text   | OpenAI Whisper (local `whisper` CLI / `faster-whisper` library)        |
| Diarization      | `pyannote.audio` (with HuggingFace token); fallback = none (single speaker) |
| LLM              | Ollama running **Llama3** locally; HTTP API at `http://localhost:11434`; structured/JSON-mode prompting with retry |
| Embeddings       | Local open-source model via `sentence-transformers` (default `all-MiniLM-L6-v2`, configurable) |
| Database         | PostgreSQL 15+ (relational metadata + transcript segments + action items + summaries) |
| ORM              | SQLAlchemy 2.x (async) + Alembic for migrations                        |
| File storage     | Local filesystem under `storage/recordings/` (dev); abstracted via `StorageAdapter` |
| Vector DB        | ChromaDB client (persistent at `storage/chroma/`); collection `meetings` |
| Email            | SMTP (configurable host/port/credentials); falls back to writing `.eml` to disk in dev |
| Background jobs  | APScheduler (chained: transcribe → diarize → summarize → action items → email/Jira → embed) + FastAPI `BackgroundTasks` for the first kickoff |
| Meeting platforms| Zoom Cloud Recording API, Microsoft Graph (Teams), Google Meet via Drive API — all optional, gated on credentials |
| Jira             | Atlassian Jira Cloud REST API v3 with API token auth                   |
| Frontend         | React 18 + Vite + TypeScript, React Router, Axios, plain CSS modules   |
| Containerization | `docker-compose.yml` for Postgres + ChromaDB + backend + frontend      |
| Testing          | `pytest` + `httpx.AsyncClient` (backend), Vitest + React Testing Library (frontend) |

## 3. Domain Model

### 3.1 Entities

**User** *(new in v2)*
- `id` (UUID, PK)
- `name` (string)
- `email` (string, unique)
- `role` (enum: `MEMBER`, `MANAGER`, `ADMIN`)
- `created_at` (timestamp)

Users are the people who can be assigned action items and receive notifications. They exist independently of `Participant` (which is per-meeting attendee). Action item `owner_id` and email `recipients` resolve to `User.email`.

**Meeting**
- `id` (UUID, PK)
- `title` (string, required)
- `created_at` (timestamp)
- `updated_at` (timestamp)
- `started_at` (timestamp, nullable — actual meeting start)
- `ended_at` (timestamp, nullable)
- `status` (enum: `UPLOADED`, `PROCESSING`, `READY`, `FAILED`, `EMAILED`)
  - `EMAILED` is a new terminal state set after the Phase 2 email job succeeds for a meeting.
- `duration_seconds` (float, nullable)
- `source` (enum: `UPLOAD`, `RECORDING`)
- `original_filename` (string, nullable)
- `storage_path` (string, relative path)
- `language` (string, nullable — detected by Whisper)
- `error_message` (string, nullable)
- `external_source` (enum: `LOCAL`, `ZOOM`, `TEAMS`, `GOOGLE_MEET`, nullable) — set by Phase 3 integration jobs.

**Participant**
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `name` (string)
- `email` (string, nullable)
- `role` (enum: `ATTENDEE`, `ORGANIZER`, `MANAGER`, `PROJECT_LEAD`)

**TranscriptSegment**
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `speaker_label` (string — e.g. `SPEAKER_01`)
- `speaker_name` (string, nullable — mapped from Participant if assigned)
- `start_time` (float, seconds from start)
- `end_time` (float, seconds from start)
- `text` (text)
- `confidence` (float, nullable)

**SpeakerMapping**
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `speaker_label` (string)
- `participant_id` (FK → Participant, nullable)

**Summary** *(promoted from placeholder in Phase 4)*
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting, unique)
- `executive_summary` (text)
- `key_points` (JSONB — list of strings)
- `decisions` (JSONB — list of strings)
- `risks` (JSONB — list of strings)
- `next_steps` (JSONB — list of strings)
- `model` (string — e.g. `llama3:8b`)
- `generated_at` (timestamp)
- `needs_manual_review` (bool) — true if LLM output was malformed and the fallback (raw sections from heuristic or empty) was used.

**ActionItem** *(promoted from placeholder in Phase 5)*
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `task` (text)
- `owner_id` (FK → User, nullable — resolved by LLM from transcript)
- `owner_name_raw` (string, nullable — name as it appeared in transcript before resolution)
- `due_date` (date, nullable)
- `due_date_source` (enum: `LLM`, `NL_PARSER`, `MANUAL`, nullable)
- `status` (enum: `OPEN`, `DONE`, `CANCELLED`)
- `confidence` (float, nullable — LLM confidence)
- `created_at`, `updated_at` (timestamps)
- `source_text` (text, nullable — the transcript snippet the item was extracted from, for traceability)

**JiraLink** *(promoted from placeholder in Phase 6)*
- `id` (UUID, PK)
- `action_item_id` (FK → ActionItem, unique)
- `meeting_id` (FK → Meeting, denormalized for fast lookup)
- `jira_key` (string — e.g. `PROJ-123`)
- `jira_url` (string)
- `created_at` (timestamp)
- `error_message` (text, nullable — populated on failed push)

**Notification** *(new in v2, Phase 2)*
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting, nullable)
- `user_id` (FK → User, nullable)
- `recipient_email` (string)
- `channel` (enum: `EMAIL`)
- `kind` (enum: `SUMMARY`, `ACTION_ITEM_ASSIGNED`, `JIRA_CREATED`)
- `subject` (string)
- `status` (enum: `QUEUED`, `SENT`, `FAILED`, `SKIPPED`)
- `error_message` (text, nullable)
- `created_at`, `sent_at` (timestamps)

**EmbeddingChunk** *(promoted from placeholder in Phase 7)*
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `chunk_index` (int)
- `text` (text)
- `vector_id` (string — ChromaDB id)
- `source_type` (enum: `TRANSCRIPT`, `SUMMARY`, `DECISION`, `ACTION_ITEM`)
- `speaker_label` (string, nullable)
- `start_time` (float, nullable — segment start if from transcript)
- `end_time` (float, nullable)
- `created_at` (timestamp)

**JobRun** (audit trail for processing)
- `id` (UUID, PK)
- `meeting_id` (FK → Meeting)
- `job_type` (enum: `TRANSCRIBE`, `DIARIZE`, `SUMMARIZE`, `EXTRACT_ACTIONS`, `EMAIL`, `JIRA`, `EMBED`, `ZOOM_POLL`, `TEAMS_POLL`, `MEET_POLL`)
- `status` (enum: `PENDING`, `RUNNING`, `SUCCESS`, `FAILED`)
- `started_at`, `finished_at` (timestamps)
- `error_message` (text, nullable)

### 3.2 Removed (no longer deferred)
The "Deferred Entities" subsection from spec v1 is removed. The entities previously listed there (`Summary`, `ActionItem`, `JiraLink`, `EmbeddingChunk`) are now full citizens with real columns as documented in §3.1.

## 4. Functional Requirements

### FR-1: Upload Meeting Audio/Video
- **API:** `POST /api/meetings` (multipart/form-data: `file`, `title`)
- **Accept:** `audio/mpeg` (`.mp3`), `audio/wav` (`.wav`), `video/mp4` (`.mp4`). Max size 500 MB (configurable).
- **Behavior:** Validate file type/size, save to `storage/recordings/{uuid}.{ext}`, create `Meeting` row with `status=UPLOADED`, enqueue processing, return `201` with the new meeting.
- **Rejection:** 415 (unsupported type), 413 (too large), 400 (missing title).

### FR-2: Start/Stop Browser Recording
- **API:** `POST /api/meetings/recording/start` (body: `{title}`) → `{meeting_id, started_at}`.
- **API:** `POST /api/meetings/recording/{meeting_id}/stop` (body: multipart audio blob from `MediaRecorder`) → marks meeting ended and enqueues processing.
- **Browser:** `MediaRecorder` captures mic, produces `audio/webm` (we accept and transcode via ffmpeg if needed, otherwise store as `.webm` and configure Whisper to accept it).
- **Status codes:** 201 (start), 200 (stop), 404 (unknown meeting), 409 (already started/stopped).

### FR-3: List & Retrieve Meetings
- `GET /api/meetings?limit=20&offset=0&q=search` — paginated list, optional title search.
- `GET /api/meetings/{id}` — full record incl. participants, segment count, status.
- `GET /api/meetings/{id}/transcript` — full transcript as ordered segments.
- `GET /api/meetings/{id}/audio` — stream the original file (HTTP range supported).
- 200 on success, 404 if missing.

### FR-4: Manage Participants
- `POST /api/meetings/{id}/participants` — `{name, email?, role?}`.
- `GET /api/meetings/{id}/participants` — list.
- `DELETE /api/meetings/{id}/participants/{pid}` — remove.
- 201/200/204/404/400 as appropriate.

### FR-5: Speaker Mapping
- `GET /api/meetings/{id}/speakers` — list distinct `speaker_label` values with segment count.
- `PUT /api/meetings/{id}/speakers/{label}` — `{participant_id}` to map a diarized label to a participant; updates all segments.
- `PUT /api/meetings/{id}/speakers` — bulk mapping `{label: participant_id}`.

### FR-6: Speech-to-Text + Diarization Pipeline
- Triggered automatically on upload / recording-stop, or manually via `POST /api/meetings/{id}/reprocess`.
- Steps:
  1. Audio preprocessing via ffmpeg (mono 16kHz WAV) into `storage/processed/{uuid}.wav`.
  2. Whisper transcription → segments with timestamps. Language auto-detected.
  3. `pyannote.audio` diarization → speaker labels per time range.
  4. Align Whisper segments with diarization by time-overlap → assign `speaker_label` to each segment.
  5. Persist `TranscriptSegment` rows.
  6. Update meeting: `status=READY`, `language`, `duration_seconds`.
- `JobRun` rows track each step.
- 200 on enqueue, 202 if already running.

### FR-7: Edit Transcript
- `PATCH /api/meetings/{id}/segments/{segment_id}` — `{text?, speaker_label?}`.
- 200 on update, 404 if missing, 400 if meeting not `READY`.

### FR-8: Meeting Summary (LLM, Ollama / Llama3) *(promoted from DEFERRED in Phase 4)*
- `GET /api/meetings/{id}/summary` → returns the persisted `Summary` row for the meeting. 200 on success, 404 if the meeting has no summary yet (e.g. pipeline hasn't run).
- Schema: `{meeting_id, executive_summary, key_points[], decisions[], risks[], next_steps[], model, generated_at, needs_manual_review}`.
- Triggered automatically by the pipeline after transcription + diarization are both complete. May also be regenerated manually via `POST /api/meetings/{id}/summary/regenerate` (200, queues a fresh job).
- Implementation rules:
  - Use Ollama HTTP API (`POST http://localhost:11434/api/generate` with `format: "json"` or `POST /api/chat` with `format: "json"`) to force structured JSON output.
  - The prompt must request the five sections (executive summary, key points, decisions, risks, next steps) and instruct the model to return valid JSON only.
  - Parse the response, validate shape, retry up to 2 times on malformed output, then mark `needs_manual_review=true` and persist whatever partial/empty sections were extracted.
  - If Ollama is unreachable, return 503 with a clear error; do **not** silently succeed.
  - If the meeting is not `READY`, return 409 with `code="NOT_READY"`.

### FR-9: Action Items (LLM extraction + NL deadline parsing) *(promoted from DEFERRED in Phase 5)*
- `GET /api/meetings/{id}/action-items` → `{items: [...], status: "OK"}`. Items sorted by `due_date ASC NULLS LAST`, then `created_at ASC`.
- `POST /api/meetings/{id}/action-items` → body `{task, owner_name?, due_date_raw?}`; creates a manual action item with `due_date_source="MANUAL"`, `status="OPEN"`. 201 on success.
- `PATCH /api/meetings/{id}/action-items/{item_id}` → body `{status?, owner_id?, due_date?, task?}`; 200 on update, 404 if missing.
- Item schema: `{id, meeting_id, task, owner_id, owner_name_raw, due_date, due_date_source, status, confidence, source_text, created_at, updated_at}`.
- Triggered automatically by the pipeline once summary is generated. Uses Ollama (same client as FR-8) with a JSON-mode prompt to extract `(task, owner_name, due_text)` triples, then runs the Phase 2 NL deadline parser on `due_text` to resolve to a date. Owner name is fuzzy-matched against `User` table; if no match, `owner_id` is null and `owner_name_raw` is kept.
- `needs_manual_review` from the summary job propagates: if the LLM extractor returns malformed JSON, the meeting's action items are flagged for manual review via a `Notification(kind="ACTION_ITEM_ASSIGNED")` for the meeting organizer.
- 404 if meeting not found; 409 if meeting not `READY`.

### FR-10: Jira Integration *(promoted from DEFERRED in Phase 6)*
- `POST /api/meetings/{id}/jira/push` → body `{action_item_ids?: string[]}` (defaults to all `OPEN` items without an existing `JiraLink`). Creates a Jira issue for each, stores the returned key/URL on `JiraLink`. 200 with `{created: [...], skipped: [...], failed: [{action_item_id, error}]}`.
- `GET /api/meetings/{id}/jira/links` → list of `JiraLink` rows for the meeting.
- Auth: API token via `JIRA_BASE_URL`, `JIRA_USER_EMAIL`, `JIRA_API_TOKEN` in `.env`. Project key defaults to `JIRA_PROJECT_KEY`.
- Failure semantics: if credentials are missing, return 503 `JIRA_NOT_CONFIGURED` with a clear message; if the API call fails for one item, record `error_message` on the `JiraLink` row and continue with the rest. Never crash the whole batch.
- Skip semantics: when `action_item_ids` is empty / null, items that already have a successful `JiraLink` (no `error_message`) are skipped (added to the `skipped` list) rather than re-pushed. Items whose last attempt recorded an `error_message` are retried (the row's `error_message` is overwritten on the new outcome).
- Triggered automatically by the pipeline after action items are extracted (if `JIRA_AUTO_PUSH=true` in env).

### FR-11: Email Summary
- `POST /api/meetings/{id}/email` — body `{recipients?: string[]}` (defaults to all participant emails).
- Body of email (plain text + minimal HTML) contains: title, date, duration, language, executive summary, action items table (with Jira links when present), link back to UI.
- Uses SMTP if configured, else writes to `storage/emails/{meeting_id}.eml` and returns the path.
- 202 (queued/sent), 400 if no recipients, 500 on SMTP failure (also persisted in `JobRun`).
- 202 response body: `{sent: [...recipients], fallback_path?: string}`.

### FR-12: Meeting Search
- `GET /api/search?q=...&limit=10&meeting_id?` — returns `{meetings: [{meeting, matches: [{chunk_id, text, score, source_type, speaker_label, start_time, end_time, meeting_id}]}]}`.
- Backed by ChromaDB in Phase 7 (see FR-21). Until Phase 7 lands, the implementation uses PostgreSQL `ILIKE` over `TranscriptSegment.text` and `Meeting.title` as a fallback. Both implementations must return the same response shape so the frontend does not need to change.
- Only `READY` meetings are searchable.
- Empty query → 400.

### FR-13: AI Chat (RAG-grounded) *(promoted from DEFERRED in Phase 7)*
- `POST /api/chat` — body `{question: string, meeting_id?: string, top_k?: int=5}`.
- Response: `{answer: string, status: "OK", citations: [{meeting_id, meeting_title, chunk_id, text, source_type, speaker_label, start_time, end_time, score}]}`.
- Pipeline: embed question with the same model used for indexing → query ChromaDB collection `meetings` for top_k chunks (filtered by `meeting_id` if provided) → build a context block with each chunk prefixed by `[meeting_title @ start–end · speaker]` → call Ollama with a system prompt that instructs: "Answer ONLY using the provided context. If the context is insufficient, say so. Cite which meeting and timestamp you used." → return answer + citations.
- If no chunks are retrieved (similarity below threshold), return 200 with `answer="I don't have enough information in the meeting corpus to answer that."` and empty citations.
- 400 if `question` is empty. 503 if Ollama is unreachable.

### FR-14: Health & Status
- `GET /api/health` → `{status: "ok", db: "ok", whisper_available: bool, diarization_available: bool, ollama_available: bool, chroma: bool, integrations: {zoom: bool, teams: bool, google_meet: bool, jira: bool}}`. The `chroma` field is a real `bool` probe (backed by a 2 s `chroma.ping()` call), not a string placeholder.
- `GET /api/jobs/{meeting_id}` → list of `JobRun` for a meeting.

### FR-15: Users (Phase 2)
- `GET /api/users` → 200 list.
- `POST /api/users` → body `{name, email, role?}`; 201 on create, 409 on email conflict.
- `GET /api/users/{id}` → 200 / 404.
- `PATCH /api/users/{id}` → body partial `{name?, email?, role?}`; 200 / 404 / 409.
- `DELETE /api/users/{id}` → 204 / 404.
- Required so the LLM owner resolution in FR-9 and the per-recipient email routing in FR-16 have an authoritative list.

### FR-16: Per-Assignee Email Notifications (Phase 2)
- Triggered automatically after the meeting's action items are extracted (FR-9) and Jira push (FR-10) completes.
- For each `ActionItem` with a resolved `owner_id`, send a personalized email to that user containing: the task, due date, the meeting title + date, the Jira link (if any), and a link to the meeting detail page.
- The existing `POST /api/meetings/{id}/email` (FR-11) is kept for the "send the full meeting summary to all participants" flow. The new behavior is **additive**: it writes one `Notification` row per (action item, owner) and dispatches per-assignee.
- A `Notification` row is created for every dispatch attempt (`QUEUED → SENT | FAILED | SKIPPED`).
- If `JIRA_AUTO_PUSH=false` or Jira is not configured, the email omits the Jira link line but is still sent.
- SMTP failures are isolated per-recipient: one failed delivery does not stop others.

### FR-17: Natural-Language Deadline Parsing (Phase 2)
- A pure-Python module `services/deadlines.py` (no LLM dependency) that parses phrases like "by next Friday", "end of month", "in two weeks", "2026-08-15" into `datetime.date` objects.
- Used by FR-9 to resolve `due_text` from the LLM into `due_date`.
- Returns `(date | None, confidence: float)` so the caller can fall back to `due_date_source="LLM"` (raw text only) when confidence < 0.5.
- Covers at minimum: ISO dates, `MM/DD/YYYY`, `DD/MM/YYYY` (configurable default), weekday names + offsets ("next Tuesday"), "tomorrow", "today", "in N days/weeks/months", "end of week", "end of month", "Q1 2027" (defaults to last day of quarter).

### FR-18: Meeting Platform Integrations (Phase 3) — Zoom
- `GET /api/integrations/zoom/recordings` → 200 with `{available: bool, reason?: string, recordings: [...]}`.
- `POST /api/integrations/zoom/recordings/{recording_id}/import` → body `{meeting_title?}`; creates a `Meeting` row with `external_source="ZOOM"`, downloads the recording, stores it under `storage/recordings/{uuid}.{ext}`, enqueues the pipeline. 201 on success, 503 if credentials missing.
- Background APScheduler job `zoom_poll_recordings` runs every `ZOOM_POLL_INTERVAL_MIN` minutes (default 15), discovers new cloud recordings via the Zoom API, imports them automatically if `ZOOM_AUTO_IMPORT=true`.
- Credentials: `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET` (Server-to-Server OAuth) in `.env`. If any is missing, all Zoom endpoints return 503 `ZOOM_NOT_CONFIGURED` and the scheduled job no-ops.
- Webhook receiver `POST /api/webhooks/zoom` validates the `x-zm-signature` header against `ZOOM_WEBHOOK_SECRET` and creates a `Meeting` row when a `recording.completed` event arrives. Invalid signature → 401.

### FR-19: Meeting Platform Integrations (Phase 3) — Microsoft Teams
- Same shape as FR-18 but for Teams via Microsoft Graph (`/me/onlineMeetings/{id}/recordings`).
- Credentials: `TENANT_ID`, `TEAMS_CLIENT_ID`, `TEAMS_CLIENT_SECRET` (client credentials flow). Missing → 503 `TEAMS_NOT_CONFIGURED`.
- Background job `teams_poll_recordings`; webhook receiver `POST /api/webhooks/teams` validates the Graph subscription notification token.
- `external_source="TEAMS"` on imported meetings.

### FR-20: Meeting Platform Integrations (Phase 3) — Google Meet
- Imports via Google Drive API (Meet recordings land in the organizer's Drive under `Meet Recordings/`).
- Credentials: `GOOGLE_SERVICE_ACCOUNT_JSON` (path to a service-account JSON file) or `GOOGLE_OAUTH_REFRESH_TOKEN` + `GOOGLE_CLIENT_ID` + `GOOGLE_CLIENT_SECRET`. Missing → 503 `GOOGLE_MEET_NOT_CONFIGURED`.
- Background job `meet_poll_recordings`; webhook receiver `POST /api/webhooks/google_meet` validates the `X-Goog-Channel-Token` header. (Path updated 2026-07-22 to match the `/api/integrations/google_meet/...` integration prefix; the prior text said `/api/webhooks/google`.)
- `external_source="GOOGLE_MEET"` on imported meetings.

### FR-21: Embedding Pipeline (Phase 7)
- Triggered automatically after a meeting's `Summary` row exists.
- Chunking strategy (not fixed-size):
  - For each `TranscriptSegment` whose speaker is identified, group consecutive same-speaker segments up to ~400 tokens; if a single segment exceeds 400 tokens, split on sentence boundaries.
  - Add one chunk per `Summary.decisions[]` entry (typed `DECISION`).
  - Add one chunk per `Summary.next_steps[]` entry (typed `ACTION_ITEM`, no `speaker_label`).
  - Add one chunk containing the `executive_summary` (typed `SUMMARY`).
- Embedding model: configurable via `EMBEDDING_MODEL` env var (default `sentence-transformers/all-MiniLM-L6-v2`).
- Persistence: rows in `embedding_chunks` + vectors in ChromaDB collection `meetings` keyed by `chunk.id` (UUID). Metadata: `{meeting_id, source_type, speaker_label, start_time, end_time, chunk_index}`.
- Re-embedding: if a meeting's transcript is edited (FR-7), the embedding job for that meeting is enqueued and replaces existing chunks for that meeting.
- Failure: the `JobRun(EMBED)` is marked `FAILED` but the meeting stays `READY`. Search/chat degrade gracefully to PostgreSQL `ILIKE` (see FR-12 fallback).

### FR-22: Graceful Integration Fallback (cross-cutting)
- Every external integration (Jira, Zoom, Teams, Google Meet, Ollama, ChromaDB) is **optional**. The pipeline must never crash the meeting processing because of a missing integration.
- Health endpoint (FR-14) reports per-integration availability.
- Every integration's background job checks credentials at the top of `run()` and no-ops with a clear `JobRun(FAILED, "SKIPPED: <integration> not configured")` if absent.
- Frontend `/settings` page lists each integration with a "Configured: yes/no" badge and a "Test connection" button that calls the integration's ping endpoint.

## 5. API Conventions

- All responses JSON. Errors: `{"error": {"code": "STRING_CODE", "message": "...", "details": {...}}}`.
- IDs are UUIDv4 strings.
- Timestamps ISO 8601 UTC.
- Pagination: `limit` (max 100, default 20), `offset` (default 0). Responses include `total` when applicable.
- CORS: allow `http://localhost:5173` (Vite dev) in dev; configurable via `CORS_ORIGINS` env var.

## 6. Non-Functional Requirements

- **NFR-1:** Upload of a 100 MB MP4 returns 201 within 2 s (before processing).
- **NFR-2:** Transcription job must be cancellable via `POST /api/meetings/{id}/reprocess?cancel=true`.
- **NFR-3:** All endpoints documented via OpenAPI (FastAPI auto-generates at `/docs`).
- **NFR-4:** Backend logs structured JSON to stdout.
- **NFR-5:** Database schema is created via Alembic migrations on container start.
- **NFR-6:** No hardcoded secrets. All config via `.env`.
- **NFR-7:** Code is linted: `ruff` (backend), `eslint` (frontend).
- **NFR-8:** Tests run with no external services (Postgres mocked or SQLite-in-test for unit tests; integration tests require Postgres).
- **NFR-9:** Frontend accessible — semantic HTML, keyboard-navigable, color contrast ≥ AA.

## 7. Frontend Pages

| Route                       | Purpose                                                                 |
|----------------------------|-------------------------------------------------------------------------|
| `/`                        | Dashboard: list of meetings with status badges, search bar, "New Meeting" button |
| `/meetings/new`            | Upload form (drag-drop) + "Start Recording" button                      |
| `/meetings/:id`            | Meeting detail: player + transcript (timestamped) + tabs: Summary, Action Items, Email, Jira |
| `/meetings/:id/edit-speakers` | UI to map SPEAKER_01 → Participant                                    |
| `/search`                  | Search results page (semantic results post-Phase 7; keyword pre-Phase 7) |
| `/chat`                    | RAG chat UI: question box + answer + clickable citations back to meeting/timestamp |
| `/users`                   | User list + create form (Phase 2)                                       |
| `/settings`                | Per-integration status, "Test connection" buttons, env-driven config    |

All "Coming soon" panels from spec v1 are removed; the corresponding pages now render real content (or a clear "no data yet" empty state for new meetings).

## 8. Configuration (.env)

```
# --- Core (Phase 1) ---
DATABASE_URL=postgresql+asyncpg://ama:ama@db:5432/ama
STORAGE_DIR=./storage
WHISPER_MODEL=base
WHISPER_DEVICE=cpu
HF_TOKEN=                       # required for pyannote diarization
ENABLE_DIARIZATION=true
SMTP_HOST=localhost
SMTP_PORT=1025
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM=ama@example.com
CORS_ORIGINS=http://localhost:5173
CHROMA_PERSIST_DIR=./storage/chroma
MAX_UPLOAD_MB=500

# --- LLM (Phase 4 / 5) ---
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3:8b
LLM_TEMPERATURE=0.2
LLM_MAX_RETRIES=2
# Kill switch for the auto-summary pipeline (default on; tests
# set this to false to keep the pipeline deterministic).
ENABLE_SUMMARY_PIPELINE=true
# Kill switch for the auto action-item extraction pipeline
# (default on; tests set this to false).
ENABLE_ACTION_ITEM_PIPELINE=true

# --- Embeddings (Phase 7) ---
EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2
EMBEDDING_DEVICE=cpu
# Kill switch for the auto-embedding pipeline (default on).
ENABLE_EMBEDDINGS_PIPELINE=true
# Similarity threshold below which a chat retrieval is considered
# "no relevant context" → the chat route returns the
# "I don't have enough information..." fallback answer.
CHAT_SIMILARITY_THRESHOLD=0.3

# --- Email (Phase 2) ---
EMAIL_PER_ASSIGNEE=true
EMAIL_FALLBACK_TO_DISK=true

# --- Jira (Phase 6) ---
JIRA_AUTO_PUSH=false
JIRA_BASE_URL=
JIRA_USER_EMAIL=
JIRA_API_TOKEN=
JIRA_PROJECT_KEY=MEET

# --- Zoom (Phase 3) ---
ZOOM_AUTO_IMPORT=false
ZOOM_POLL_INTERVAL_MIN=15
ZOOM_ACCOUNT_ID=
ZOOM_CLIENT_ID=
ZOOM_CLIENT_SECRET=
ZOOM_WEBHOOK_SECRET=

# --- Microsoft Teams (Phase 3) ---
TEAMS_AUTO_IMPORT=false
TEAMS_POLL_INTERVAL_MIN=15
TENANT_ID=
TEAMS_CLIENT_ID=
TEAMS_CLIENT_SECRET=

# --- Google Meet (Phase 3) ---
GOOGLE_MEET_AUTO_IMPORT=false
GOOGLE_MEET_POLL_INTERVAL_MIN=15
GOOGLE_SERVICE_ACCOUNT_JSON=
GOOGLE_OAUTH_REFRESH_TOKEN=
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GOOGLE_WEBHOOK_SECRET=
```

## 9. Project Layout

```
ai-meeting-assistant/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── config.py
│   │   ├── db.py
│   │   ├── models/
│   │   ├── schemas/
│   │   ├── api/
│   │   │   └── routes/
│   │   │       ├── meetings.py
│   │   │       ├── recording.py
│   │   │       ├── participants.py
│   │   │       ├── speakers.py
│   │   │       ├── transcript.py
│   │   │       ├── summary.py
│   │   │       ├── action_items.py
│   │   │       ├── jira.py
│   │   │       ├── email.py
│   │   │       ├── chat.py
│   │   │       ├── search.py
│   │   │       ├── users.py          # Phase 2
│   │   │       ├── notifications.py  # Phase 2
│   │   │       ├── integrations_zoom.py
│   │   │       ├── integrations_teams.py
│   │   │       ├── integrations_google_meet.py
│   │   │       ├── webhooks.py       # Phase 3
│   │   │       ├── health.py
│   │   │       └── jobs.py
│   │   ├── services/
│   │   │   ├── storage.py
│   │   │   ├── transcribe.py
│   │   │   ├── diarize.py
│   │   │   ├── emailer.py
│   │   │   ├── search.py
│   │   │   ├── job_registry.py
│   │   │   ├── deadlines.py          # Phase 2 NL parser
│   │   │   ├── notifications.py      # Phase 2 per-assignee
│   │   │   ├── llm.py                # Phase 4 Ollama client
│   │   │   ├── embeddings.py         # Phase 7
│   │   │   ├── rag.py                # Phase 7 retrieval + chat
│   │   │   ├── jira.py               # Phase 6
│   │   │   └── integrations/
│   │   │       ├── __init__.py
│   │   │       ├── zoom.py           # Phase 3
│   │   │       ├── teams.py          # Phase 3
│   │   │       └── google_meet.py    # Phase 3
│   │   ├── scheduler.py              # APScheduler registration
│   │   └── pipeline.py               # orchestrates full chain
│   ├── alembic/
│   ├── tests/
│   ├── pyproject.toml
│   └── Dockerfile
├── frontend/
│   ├── src/
│   │   ├── pages/
│   │   │   ├── Dashboard.tsx
│   │   │   ├── NewMeeting.tsx
│   │   │   ├── MeetingDetail.tsx
│   │   │   ├── EditSpeakers.tsx
│   │   │   ├── Search.tsx
│   │   │   ├── Chat.tsx              # Phase 7
│   │   │   ├── Users.tsx             # Phase 2
│   │   │   └── Settings.tsx          # extended Phase 3/6
│   │   ├── components/
│   │   ├── api/
│   │   ├── types.ts
│   │   └── App.tsx
│   ├── package.json
│   └── Dockerfile
├── storage/                        # gitignored
│   ├── recordings/
│   ├── processed/
│   ├── emails/
│   └── chroma/
├── docker-compose.yml
├── .env.example
├── README.md
└── spec/
    ├── spec.md
    ├── implementation.md
    ├── test-report.md
    ├── critique.md
    └── verification.md
```

## 10. Out of Scope (this build)

- Per-user authentication (single shared workspace; `User` records exist for assignment + email routing, not login).
- Calendar / event creation (we ingest recordings after the fact).
- Real-time (live) transcription.
- Mobile native apps.
- Multi-tenant isolation.
- Cloud deployment configs beyond `docker-compose` (local-first; no AWS/GCP/Azure manifests).
- Cloud-hosted LLM APIs (Ollama runs locally).

### 10.1 Phase → Requirement Map
| Phase | Requirements introduced |
|------:|-------------------------|
| 2 | FR-15 (users), FR-16 (per-assignee email), FR-17 (NL deadline parser) |
| 3 | FR-18 (Zoom), FR-19 (Teams), FR-20 (Google Meet) |
| 4 | FR-8 promoted (LLM summary) |
| 5 | FR-9 promoted (LLM action items) |
| 6 | FR-10 promoted (Jira) |
| 7 | FR-13 promoted (RAG chat), FR-21 (embeddings), FR-12 upgraded to ChromaDB |
| 8 | FR-22 (graceful integration fallback) end-to-end, polish, final README |

## 11. Acceptance Criteria (for the verifier)

### 11.1 Phase 1 Acceptance (already verified PASS on 2026-07-16, kept for reference)
The Phase 1 implementation is acceptable iff:
1. All FR-1 through FR-7, FR-11, FR-12 (keyword), FR-14 endpoints exist, return the documented status codes, and persist/return the documented shape.
2. FR-8, FR-9, FR-10, FR-13 endpoints return their documented `DEFERRED` payloads.
3. Uploading a small sample MP3/WAV (≤ 30 s) results in a `Meeting` reaching `status=READY` with at least one `TranscriptSegment` row (when Whisper is available; otherwise a `SKIPPED` JobRun is recorded and the test is marked as a soft pass).
4. The React frontend renders all pages in §7, talks to the backend, and renders the "Coming soon" panels for deferred features.
5. `docker compose up` brings up Postgres + backend + frontend; `http://localhost:5173` loads the dashboard; `http://localhost:8000/docs` shows the OpenAPI UI.
6. `pytest` passes in CI mode (tests skip heavy external dependencies gracefully).
7. `ruff check backend` and `npm run lint` exit 0.

### 11.2 Phase 2 Acceptance (Users, NL Deadlines, Per-Assignee Email)
8. `services/deadlines.py` exists with unit tests covering at minimum: ISO dates, weekday offsets, "tomorrow", "in N days/weeks/months", "end of month", "Q1 2027", and an unparseable string → `(None, 0.0)`.
9. `User` table exists with the columns in §3.1. `POST /api/users` returns 201 on create, 409 on duplicate email, 400 on missing name/email.
10. The per-assignee email trigger (FR-16) is implemented as a hook that fires whenever action items are dispatched (Phase 5 will call it). Unit-tested with a fake extractor.
11. A `Notification` row is created for every per-assignee dispatch. SMTP failure on one recipient does not block the others.

### 11.3 Phase 3 Acceptance (Zoom, Teams, Google Meet)
12. The three `GET /api/integrations/<platform>/recordings` endpoints exist; with credentials absent, all return 503 with the platform-specific `*_NOT_CONFIGURED` code.
13. With credentials present, each endpoint makes a real (mocked in tests) HTTP call to the platform's API. A new recording can be imported via `POST /api/integrations/<platform>/recordings/{id}/import`, which creates a `Meeting` with the right `external_source` and enqueues the pipeline.
14. Webhook receivers exist at `/api/webhooks/zoom`, `/api/webhooks/teams`, `/api/webhooks/google_meet`. Each validates its platform's signature/token; invalid → 401.
15. APScheduler jobs `zoom_poll_recordings`, `teams_poll_recordings`, `meet_poll_recordings` are registered. With credentials absent, each no-ops with a `JobRun(FAILED, "SKIPPED: <platform> not configured")`.
16. The Settings page shows the per-integration "Configured" badge and a "Test connection" button per integration.

### 11.4 Phase 4 Acceptance (LLM Summary)
17. Ollama client `services/llm.py` wraps `POST {OLLAMA_BASE_URL}/api/generate` (or `/api/chat`) with `format: "json"`. Unit-tested with `httpx.MockTransport`.
18. `GET /api/meetings/{id}/summary` returns the persisted `Summary` row. Status codes: 200 with the row on success, 404 `SUMMARY_NOT_FOUND` if no summary exists yet, 409 `MEETING_NOT_READY` if the meeting is not READY, 404 `MEETING_NOT_FOUND` for an unknown id. `POST /api/meetings/{id}/summary/regenerate` additionally returns 503 `OLLAMA_UNAVAILABLE` when the regenerate path is invoked and Ollama is unreachable. The `GET` endpoint does not return 503 — it only returns 404 / 409.
19. A test asserts the JSON prompt, JSON parsing, retry on malformed output (up to 2 retries), and `needs_manual_review=true` on final failure.
20. Summary pipeline job is enqueued automatically after the meeting reaches `READY` (i.e. after diarization).

### 11.5 Phase 5 Acceptance (Action Item Extraction)
21. `GET /api/meetings/{id}/action-items` returns the persisted items. `POST` creates a manual item with `due_date_source="MANUAL"`. `PATCH` updates fields.
22. The extractor calls Ollama with a JSON-mode prompt, parses `(task, owner_name, due_text)` triples, runs `services/deadlines.py` on `due_text`, and resolves `owner_name` against the `User` table (fuzzy match).
23. Confidence < 0.5 from the deadline parser falls back to `due_date=NULL` and `due_date_source="LLM"`.
24. The full action item extraction is a background job; the extractor is unit-tested with a mock LLM and a mock user list.

### 11.6 Phase 6 Acceptance (Jira)
25. `POST /api/meetings/{id}/jira/push` creates a Jira issue per item via the REST API v3. `GET /api/meetings/{id}/jira/links` returns the stored `JiraLink` rows.
26. With `JIRA_*` env vars absent, the endpoint returns 503 `JIRA_NOT_CONFIGURED`. The scheduled auto-push job no-ops with a `SKIPPED` `JobRun`.
27. A failed single-item Jira call records `error_message` on the `JiraLink` row and continues with the rest; the response includes `failed: [{action_item_id, error}]`.

### 11.7 Phase 7 Acceptance (Embeddings + RAG Chat)
28. The embedding pipeline (FR-21) is triggered after a meeting's `Summary` is generated. Chunks are created per the rules in FR-21 and stored in `embedding_chunks` + ChromaDB collection `meetings`.
29. `GET /api/search?q=...` now queries ChromaDB and returns the same response shape as Phase 1's keyword fallback. Only `READY` meetings are searchable.
30. `POST /api/chat` returns `{answer, status: "OK", citations: [...]}` with at least one citation when chunks were retrieved. The answer prompt instructs the LLM to ground itself in the retrieved context.
31. With no relevant chunks (similarity below threshold), the answer is `"I don't have enough information in the meeting corpus to answer that."` and citations is `[]`.
32. A unit test asserts the citation format includes `meeting_id`, `meeting_title`, `start_time`, `end_time`, `speaker_label` (where applicable), and `source_type`.
33. The embedding job is re-triggered on `PATCH /api/meetings/{id}/segments/{segment_id}` for the affected meeting.

### 11.8 Phase 8 Acceptance (End-to-End, Polish, Packaging)
34. The full pipeline runs end-to-end on a short test audio file: upload → transcribe → diarize → summarize → extract action items → per-assignee email → Jira push (when configured) → embed → ask a question in chat. A report (`spec/e2e-report.md`) is generated describing each step's outcome.
35. The Settings page lists every integration with status, env var name, and a "Test connection" button.
36. The final `README.md` documents: architecture overview, fresh setup on Windows, all env vars, how to run each service (Docker + local), and known limitations.
37. `docker compose up` brings up Postgres + ChromaDB + backend + frontend; the dashboard at `http://localhost:5173` loads; the OpenAPI UI at `http://localhost:8000/docs` is reachable; the chat UI works (RAG path) with at least one ingested meeting.
38. `pytest` passes (with all LLM/integration tests either mocked or marked `xfail` if credentials are absent).
39. `ruff check backend` and `npm run lint` exit 0.
40. The final zip contains the full project, with `PROGRESS.md` summarizing what was built, what is stubbed, and what would be next after Phase 8.
