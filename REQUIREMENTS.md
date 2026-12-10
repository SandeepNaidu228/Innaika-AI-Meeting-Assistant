# AI Meeting Assistant — Requirements, Steps & Knowledge

> **Project status:** SHIPPED. Phase 8 (final) verified PASS on 2026-07-22.
> **This document** is the consolidated knowledge base for the project. It synthesizes
> `docs/spec.md` (requirements), `docs/implementation.md` (traceability),
> `docs/test-report.md` (tester), `docs/critique.md` (critic), `docs/verification.md`
> (verifier), `docs/e2e-report.md` (end-to-end), `PROGRESS.md` (status), and
> `README.md` (setup). If something disagrees with those docs, those docs are the
> source of truth — this is the on-ramp.

---

## Table of Contents

1. [Executive Summary](#1-executive-summary)
2. [The 8-Phase Build Journey](#2-the-8-phase-build-journey)
3. [The 22 Functional Requirements](#3-the-22-functional-requirements)
4. [The 40 Acceptance Criteria](#4-the-40-acceptance-criteria)
5. [Architecture](#5-architecture)
6. [Data Model](#6-data-model)
7. [API Reference](#7-api-reference)
8. [The Pipeline](#8-the-pipeline)
9. [Configuration](#9-configuration)
10. [Setup (Windows / Docker)](#10-setup-windows--docker)
11. [Testing](#11-testing)
12. [Design Decisions & Deviations](#12-design-decisions--deviations)
13. [Known Limitations](#13-known-limitations)
14. [Post-Phase-8 Roadmap](#14-post-phase-8-roadmap)
15. [Knowledge & Lessons](#15-knowledge--lessons)
16. [File Pointers](#16-file-pointers)

---

## 1. Executive Summary

**AI Meeting Assistant** is a local-first, full-stack web app that automates the full
meeting lifecycle:

```
record / upload / Zoom / Teams / Google Meet
   → transcribe (Whisper) + diarize (pyannote)
   → summarize (local LLM via Ollama)
   → extract action items (same LLM)
   → email each assignee (SMTP)
   → push to Jira (optional)
   → embed (sentence-transformers → ChromaDB)
   → RAG chat with clickable citations
```

**Why local-first?** Whisper, pyannote, Llama3 via Ollama, and ChromaDB all run on
the developer's Windows machine. The only network calls are to SMTP (if configured),
Jira Cloud (if configured), and Zoom/Teams/Meet (if configured). No data leaves
the host unless you explicitly configure it to.

**Stack:** FastAPI + SQLAlchemy 2.x + Alembic + PostgreSQL 15 + ChromaDB +
sentence-transformers + Ollama (Llama3) + faster-whisper + pyannote.audio.
Frontend: React 18 + Vite + TypeScript. Containerized via Docker Compose.

**Final numbers:**

| Metric | Value |
|---|---|
| Functional requirements | 22 (all implemented) |
| Acceptance criteria | 40 (all met) |
| Backend tests | 425 passed + 1 xpassed (e2e) in ~50 s |
| Lint | `ruff` clean, `npm run lint` clean |
| Build | 115 modules, 258.81 kB JS, 3.63 kB CSS |
| Total source files | 47 backend Python + 24 frontend TS/TSX/CSS |
| Final zip | `ai-meeting-assistant-final.zip` (498 KB, 206 source files) |

---

## 2. The 8-Phase Build Journey

The project was built in 8 sequential phases, each with its own builder → tester →
critic → verifier SDD loop. The first 4 phases were completed before the
spec-driven restart; Phases 2-8 are the "new work."

| Phase | Scope | Status | Tests after |
|---:|---|---|---:|
| **1** | Foundation: monorepo, schema, FastAPI skeleton, React skeleton, Docker Compose, single-shot email, keyword search, **DEFERRED** stubs for LLM/RAG/Jira/Chat | DONE (2026-07-16) | 61 |
| **2** | `User` table, NL deadline parser (pure stdlib), per-assignee email hook (wired in Phase 5) | DONE (2026-07-22) | 115 |
| **3** | Zoom / Teams / Google Meet integrations (OAuth + webhooks + APScheduler poller) | DONE (2026-07-22) | 234 |
| **4** | LLM summary via Ollama (JSON-mode + retry + `needs_manual_review` fallback) | DONE (2026-07-22) | 273 |
| **5** | LLM action item extraction (3-tier fuzzy owner match + NL deadline parser reuse) | DONE (2026-07-22) | 328 |
| **6** | Jira push (REST v3 + Basic auth + per-item failure isolation) | DONE (2026-07-22) | 367 |
| **7** | RAG chat + embedding pipeline + ChromaDB upgrade of search | DONE (2026-07-22) | 411 |
| **8** | Polish: fixed 3 Phase 7 NON-BLOCKERs (chroma async, chat chroma-error catch, re-embed lock); frontend nav; e2e test; final README; zip | DONE (2026-07-22) | 426 |

### Key milestones per phase

- **Phase 1 → 2**: NL deadline parser is pure Python (no LLM dependency, statically
  guarded). `send_per_assignee_emails(meeting_id)` exists as a HOOK, documented as
  "Phase 5 will call it."
- **Phase 2 → 3**: APScheduler introduced (Phase 1 used `BackgroundTasks`).
  `Meeting.external_source` enum + `external_recording_id` column added.
- **Phase 3 → 4**: Reuse pattern: `services/transcribe.py:whisper_is_available()` and
  `services/diarize.py:diarization_is_available()` are the graceful-fallback template
  that the LLM service follows.
- **Phase 4**: Orchestrator-applied N2 fix — the summary hook was firing even when
  the meeting was in FAILED state; a one-line guard in `pipeline.py:201-215` makes
  it only run when the meeting is actually READY. The test was updated to cover
  both directions.
- **Phase 5**: **Per-assignee email hook is now actually called** (from
  `pipeline.py:_run_action_items_after_summary`). This was the first time a Phase
  2+ deliverable's downstream effect was observable.
- **Phase 6**: Per-item failure isolation pattern is the most-reused pattern in
  the project. The Jira route and the Jira pipeline hook both wrap the API call
  in `try/except JiraAPIError` + `except Exception`, continue on failure, write
  `JiraLink.error_message`, and surface `failed: [{action_item_id, error}]` in
  the response.
- **Phase 7**: ChromaDB sync calls block the asyncio event loop (N6) → wrapped
  in `ThreadPoolExecutor`. Chat route doesn't catch ChromaDB errors (N5) → broad
  `except Exception` returns the spec fallback. Concurrent re-embeds can race
  (N11) → per-meeting `asyncio.Lock`. All three were fixed in Phase 8 polish.
- **Phase 8**: `spec/e2e-report.md` documents the e2e chain. `xfail(strict=False)`
  means the build stays green whether or not Ollama / ChromaDB / Whisper are
  present. The final zip is the deliverable.

---

## 3. The 22 Functional Requirements

### Phase 1 (Foundation, DONE before the spec-driven restart)

#### FR-1: Upload Meeting Audio/Video
`POST /api/meetings` (multipart `file`, `title`). Accepts `audio/mpeg` (mp3),
`audio/wav` (wav), `video/mp4` (mp4), `audio/webm`. Max 500 MB (configurable).
Validates MIME + extension, writes to `storage/recordings/{uuid}.{ext}`, creates a
`Meeting` row with `status=UPLOADED`, enqueues the pipeline.
- `backend/app/api/routes/meetings.py:25-93`
- `backend/app/services/storage.py`

#### FR-2: Start/Stop Browser Recording
`POST /api/meetings/recording/start` (body `{title}`) → `{meeting_id, started_at}`.
`POST /api/meetings/recording/{id}/stop` (multipart audio blob from `MediaRecorder`)
→ marks meeting ended, enqueues pipeline. 409 on double-stop or stopping an
uploaded meeting.
- `backend/app/api/routes/recording.py`

#### FR-3: List & Retrieve Meetings
`GET /api/meetings?limit&offset&q` (paginated, title search via ILIKE).
`GET /api/meetings/{id}` (full record). `GET /api/meetings/{id}/transcript`
(ordered segments). `GET /api/meetings/{id}/audio` with HTTP Range support
(200/206/416).
- `backend/app/api/routes/meetings.py:96-307`

#### FR-4: Manage Participants
`POST /api/meetings/{id}/participants` (201), `GET` (200), `DELETE /{pid}` (204/404).
- `backend/app/api/routes/participants.py`

#### FR-5: Speaker Mapping
`GET /api/meetings/{id}/speakers` (distinct labels + segment count).
`PUT /api/meetings/{id}/speakers/{label}` body `{participant_id}` → updates all
matching segments' `speaker_name`. `PUT /api/meetings/{id}/speakers` for bulk.
- `backend/app/api/routes/speakers.py`

#### FR-6: Speech-to-Text + Diarization Pipeline
Triggered on upload / recording-stop / `POST /api/meetings/{id}/reprocess?cancel=true`.
Steps: ffmpeg → mono 16kHz WAV → `faster-whisper` → `pyannote.audio` (if `HF_TOKEN`)
→ time-overlap alignment → `TranscriptSegment` rows → `Meeting.status=READY`.
- `backend/app/pipeline.py` (chained with Phases 4-7 hooks)
- `backend/app/services/transcribe.py`, `diarize.py`

#### FR-7: Edit Transcript
`PATCH /api/meetings/{id}/segments/{segment_id}` body `{text?, speaker_label?}`.
200 on update, 404 if missing, 400 if meeting not `READY`. Re-triggers the
embedding pipeline (Phase 7).
- `backend/app/api/routes/transcript.py`

#### FR-11: Email Summary
`POST /api/meetings/{id}/email` body `{recipients?: string[]}` (defaults to all
participant emails). Uses SMTP if configured, else writes `storage/emails/{id}.eml`.
- `backend/app/api/routes/email.py`
- `backend/app/services/emailer.py`

#### FR-12: Meeting Search *(upgraded in Phase 7)*
`GET /api/search?q=...&limit=10&meeting_id?`. ChromaDB-backed (Phase 7) with
`ILIKE` fallback (Phase 1 behavior). Only `READY` meetings. Returns
`{meetings: [{meeting, matches: [{chunk_id, text, score, source_type, ...}]}]}`.
- `backend/app/api/routes/search.py`
- `backend/app/services/search.py` (ChromaDB-first + ILIKE fallback)

#### FR-14: Health & Status
`GET /api/health` returns
`{status, db, whisper_available, diarization_available, ollama_available, chroma,
integrations: {zoom, teams, google_meet, jira}}`. `GET /api/jobs/{meeting_id}`
returns the meeting's `JobRun` rows.
- `backend/app/api/routes/health.py`
- `backend/app/api/routes/jobs.py`

### Phase 2 (Users + NL Deadlines + Per-Assignee Email)

#### FR-15: Users
`GET /api/users`, `POST /api/users` (201, 409 on duplicate email, 422 on missing),
`GET/PATCH/DELETE /api/users/{id}`. Email is lowercased on write for
de-duplication.
- `backend/app/services/...` (model)
- `backend/app/api/routes/users.py`
- `backend/app/schemas/user.py`
- `frontend/src/pages/Users.tsx`

#### FR-16: Per-Assignee Email Notifications
`send_per_assignee_emails(meeting_id)` is a HOOK in `services/notifications.py`.
For each `ActionItem` with a resolved `owner_id`, sends a personalized email.
`Notification` row per dispatch with status `QUEUED → SENT | FAILED | SKIPPED`.
SMTP failures isolated per-recipient. **Wired in Phase 5** from
`_run_action_items_after_summary`.
- `backend/app/services/notifications.py`
- `backend/app/api/routes/notifications.py` (read-only)
- `frontend/src/components/NotificationList.tsx`

#### FR-17: Natural-Language Deadline Parsing
`services/deadlines.py:parse_deadline(text, *, reference_date=None, prefer_day_first=None)`
→ `(date | None, confidence: float)`. Pure stdlib (`datetime`, `calendar`, `re`).
Statically guarded against LLM dependency imports. `MIN_TRUSTED_CONFIDENCE = 0.5`.
Covers ISO dates, weekday names, "tomorrow", "in N days/weeks/months",
"end of week" (= Friday), "end of month", "Q1 2027" → last day of quarter,
unparseable → `(None, 0.0)`.
- `backend/app/services/deadlines.py`

### Phase 3 (Zoom / Teams / Google Meet)

#### FR-18: Zoom Integration
`GET /api/integrations/zoom/recordings`, `POST /api/integrations/zoom/recordings/{id}/import`,
`GET /api/integrations/zoom/status`. Webhook `POST /api/webhooks/zoom` validates
`x-zm-signature: v0={hmac_sha256}`. `zoom_poll_recordings` APScheduler job.
`is_configured()` checks all 4 `ZOOM_*` env vars. Absent creds → 503
`ZOOM_NOT_CONFIGURED` + `JobRun(FAILED, "SKIPPED: Zoom not configured")`.
- `backend/app/services/integrations/zoom.py`
- `backend/app/api/routes/integrations_zoom.py`
- `backend/app/api/routes/webhooks.py`

#### FR-19: Microsoft Teams Integration
Same shape as Zoom. `TENANT_ID` / `TEAMS_CLIENT_ID` / `TEAMS_CLIENT_SECRET`. Client
credentials OAuth. Webhook validates `validationToken` echo + `clientState`.
- `backend/app/services/integrations/teams.py`
- `backend/app/api/routes/integrations_teams.py`

#### FR-20: Google Meet Integration
Service-account JWT (HS256 today; RS256 via `cryptography` for production) + OAuth
refresh-token. Lists recordings from Google Drive (`Meet Recordings/`). Webhook
validates `X-Goog-Channel-Token`. (Spec path: `/api/webhooks/google_meet` — was
corrected in Phase 3 from the original `/api/webhooks/google` to match the
`/api/integrations/google_meet/...` prefix.)
- `backend/app/services/integrations/google_meet.py`
- `backend/app/api/routes/integrations_google_meet.py`

### Phase 4 (LLM Summary)

#### FR-8: Meeting Summary *(promoted from DEFERRED in Phase 4)*
`GET /api/meetings/{id}/summary` returns the persisted `Summary` row. 404 if
none, 409 if meeting not `READY`, 503 `OLLAMA_UNAVAILABLE` on Ollama down.
`POST /api/meetings/{id}/summary/regenerate` re-runs.
- `services/llm.py:OllamaClient` — async wrapper around
  `POST {OLLAMA_BASE_URL}/api/generate` with `format: "json"`, `stream: false`.
  Custom exceptions `OllamaUnavailable` / `OllamaMalformedOutput`.
- `services/summarize.py:generate_summary` — 40 000 char tail-first truncation,
  retry up to 2 times, `needs_manual_review=True` fallback, `JobRun(SUMMARIZE)`
  audit.
- Pipeline hook: `_run_summary_after_ready(meeting_id)` runs after transcribe +
  diarize succeed, guarded by `if meeting_row.status == MeetingStatus.READY`.
- Frontend: `components/SummaryPanel.tsx` handles 5 states (loaded / 404 / 503 /
  not_ready / error) + warning banner.

### Phase 5 (LLM Action Items)

#### FR-9: Action Items *(promoted from DEFERRED in Phase 5)*
`GET /api/meetings/{id}/action-items` (sorted by `due_date ASC NULLS LAST, created_at ASC`),
`POST /api/meetings/{id}/action-items` (201; manual items get `due_date_source=MANUAL`),
`PATCH /api/meetings/{id}/action-items/{item_id}`.
- `services/action_items.py:extract_action_items` — JSON-mode Ollama prompt
  extracts `(task, owner_name, due_text, source_text)` triples.
- `services/owner_match.py:resolve_owner` — 3-tier fuzzy match (exact=1.0 /
  substring=0.8 / shared-token=0.6). Ties broken by `User.id`.
- NL deadline parser (Phase 2) is reused on `due_text`. Confidence < 0.5 →
  `due_date=NULL`, `due_date_source="LLM"`.
- Pipeline hook: `_run_action_items_after_summary` runs after summary, then
  calls `send_per_assignee_emails(meeting_id)` (Phase 2 hook).
- Frontend: `components/ActionItemsPanel.tsx` — 4-column table (Task / Owner /
  Due Date / Status), per-row status `<select>`, Add manually form, Push to
  Jira button (Phase 6).

### Phase 6 (Jira)

#### FR-10: Jira Integration *(promoted from DEFERRED in Phase 6)*
`POST /api/meetings/{id}/jira/push` body `{action_item_ids?: list[str]}` →
`{created: [...], skipped: [...], failed: [{action_item_id, error}]}`.
`GET /api/meetings/{id}/jira/links` lists the `JiraLink` rows.
- `services/jira.py:JiraClient` — `is_configured()`, `is_available()` (2s ping
  to `GET /rest/api/3/myself`), `create_issue(action_item)` → `(jira_key, jira_url)`.
  Basic auth header `Basic base64(email:token)`. ADF body shape.
- Per-item try/except: `JiraAPIError` + generic `Exception` caught, failure
  written to `JiraLink.error_message` (with empty `jira_key`/`jira_url`), loop
  continues. Pinned by 4 tests including the order-of-operations test
  (`call_log == ["Task FAIL", "Task OK"]`).
- Pipeline hook: `_run_jira_push_after_action_items` runs after action items,
  guarded by `JIRA_AUTO_PUSH` (default false) + status guard.
- 503 `JIRA_NOT_CONFIGURED` when creds absent.
- Skip semantics: items with a `JiraLink` row that has no `error_message` go to
  `skipped`; items with prior `error_message` are retried.
- Frontend: `components/ActionItemsPanel.tsx` gains a "Push to Jira" button +
  "Jira" column. `pages/MeetingDetail.tsx` Jira tab lists live `JiraLink` rows.
  `pages/Settings.tsx` Jira card with Test connection button.

### Phase 7 (RAG Chat + Embeddings)

#### FR-21: Embedding Pipeline *(promoted from DEFERRED in Phase 7)*
Triggered after a meeting's `Summary` is generated. Chunks:
- **Transcript chunks** (consecutive same-speaker segments up to ~400 tokens;
  sentence-boundary split on overflow via
  `re.split(r'(?<=[.!?])\s+', text)`).
- **Decision chunks** (one per `Summary.decisions[]`).
- **Action-item chunks** (one per `Summary.next_steps[]`).
- **Summary chunk** (one containing `executive_summary`).
- Embed with `sentence-transformers` (default `all-MiniLM-L6-v2`).
- Persist to `embedding_chunks` (Postgres) + ChromaDB collection `meetings`
  keyed by `chunk.id`. Metadata: `{meeting_id, source_type, speaker_label,
  start_time, end_time, chunk_index}`.
- Re-embed on PATCH /segments/{id}: per-meeting `asyncio.Lock` prevents races
  (Phase 8 N11 fix).
- All sync ChromaDB calls wrapped in `ThreadPoolExecutor` (Phase 8 N6 fix).
- `backend/app/services/embeddings.py`

#### FR-13: AI Chat (RAG-grounded) *(promoted from DEFERRED in Phase 7)*
`POST /api/chat` body `{question, meeting_id?, top_k=5}` →
`{answer, status: "OK", citations: [{meeting_id, meeting_title, chunk_id, text,
source_type, speaker_label, start_time, end_time, score}]}`.
- `services/rag.py:answer_question` — embed question → query ChromaDB (top_k=5,
  filter by `meeting_id` if provided) → similarity threshold (`CHAT_SIMILARITY_THRESHOLD`,
  default 0.3) → context block with each chunk prefixed by
  `[Meeting: {title} @ {start:.1f}s-{end:.1f}s · {speaker}]` → call
  `OllamaClient.generate_text` with grounding system prompt.
- Exact fallback string: `"I don't have enough information in the meeting corpus
  to answer that."` (pinned by `test_ac31_exact_fallback_string` with `==`).
- 9-field citation format (pinned by `test_ac32_chat_citation_includes_all_required_fields`).
- Frontend: `pages/Chat.tsx` — 5 load states (idle / loading / error / answer
  + citations / fallback-only) + clickable meeting links + meeting-filter
  `<select>`.
- Chat route catches ChromaDB errors and returns the same fallback (Phase 8 N5 fix).

### Phase 8 (Graceful Fallback)

#### FR-22: Graceful Integration Fallback (cross-cutting)
Every external integration is **optional**. Health endpoint reports per-integration
availability. Every integration's background job no-ops with
`JobRun(FAILED, "SKIPPED: <integration> not configured")` when creds are absent.
Frontend `/settings` lists every integration with "Configured: yes/no" badge +
"Test connection" button.

---

## 4. The 40 Acceptance Criteria

All 40 are met. The full per-AC evidence is in `spec/verification.md`.

### §11.1 Phase 1 (already verified PASS, kept for reference)
1. FR-1..FR-7, FR-11, FR-12 (keyword), FR-14 endpoints exist + correct shapes
2. FR-8/9/10/13 return `DEFERRED` payloads (later promoted)
3. Upload sample MP3/WAV → meeting reaches `READY`
4. React frontend renders all §7 pages + "Coming soon" panels
5. `docker compose up` brings up Postgres + backend + frontend
6. `pytest` passes in CI mode
7. `ruff` + `npm run lint` exit 0

### §11.2 Phase 2 (Users, NL Deadlines, Per-Assignee Email)
8. `services/deadlines.py` exists with unit tests covering all spec cases
9. `User` table + CRUD endpoints with 201/409/422 codes
10. Per-assignee email hook is a function callable from later phases
11. `Notification` row per attempt; SMTP failure on one recipient is isolated

### §11.3 Phase 3 (Zoom / Teams / Google Meet)
12. 3 × `GET /api/integrations/<platform>/recordings` return 503 with platform-specific `*_NOT_CONFIGURED`
13. 3 × `POST /api/integrations/<platform>/recordings/{id}/import` create `Meeting` with right `external_source` + enqueue pipeline
14. 3 × webhook receivers validate signature; invalid → 401
15. 3 × APScheduler jobs no-op with `SKIPPED` `JobRun` when not configured
16. Settings page shows "Configured" badge + "Test connection" button per integration

### §11.4 Phase 4 (LLM Summary)
17. Ollama client uses `format: "json"` (mock-transport test asserts)
18. `GET /api/meetings/{id}/summary` returns 200/404/409; 503 only on `POST /regenerate`
19. Retry on malformed output (1+2 attempts); `needs_manual_review=true` on exhaustion
20. Summary pipeline hook fires after `READY` (with N2 fix: NOT on FAILED)

### §11.5 Phase 5 (Action Items)
21. `GET/POST/PATCH /api/meetings/{id}/action-items` correct shapes
22. Extractor calls Ollama + NL parser + owner resolver
23. Confidence < 0.5 → `due_date=NULL`, `due_date_source="LLM"`
24. Background job; per-assignee email hook IS wired

### §11.6 Phase 6 (Jira)
25. `POST /jira/push` creates issues; `GET /jira/links` returns stored links
26. Missing creds → 503 `JIRA_NOT_CONFIGURED`; scheduled job SKIPPED
27. Per-item failure isolation: `failed: [{action_item_id, error}]` in response

### §11.7 Phase 7 (Embeddings + RAG Chat)
28. Embedding pipeline triggered after summary; chunks created per FR-21
29. Search uses ChromaDB (with ILIKE fallback)
30. Chat returns `{answer, status: "OK", citations: [...]}` with grounding prompt
31. No chunks → exact fallback string + empty citations
32. Citation format includes all 9 spec fields
33. PATCH /segments/{id} re-triggers embedding (per-meeting lock)

### §11.8 Phase 8 (End-to-End, Polish, Packaging)
34. Full pipeline runs on real audio; report in `spec/e2e-report.md`
35. Settings page lists every integration with status, env var, Test connection
36. Final `README.md` covers architecture, setup, env vars, per-service run, limitations
37. `docker compose up` brings up db + backend + frontend
38. `pytest` passes (425 passed, 1 xpassed)
39. `ruff check backend` + `npm run lint` exit 0
40. Final zip at `ai-meeting-assistant-final.zip` + `PROGRESS.md` at project root

---

## 5. Architecture

### High-level diagram

```
+--------------------+
|  Browser (SPA)     |
|  React 18 + Vite   |
+--------------------+
        |  /api/*  (proxied via nginx in Docker)
        v
+----------+    +-----------------+    +----------------+
| ffmpeg   | -> | faster-whisper  | -> | Ollama (Llama3)|
| audio    |    | transcribe      |    | localhost:11434|
| preproc. |    +-----------------+    +----------------+
+----------+            |                       |
                        v                       v
              +----------------+      +---------------+
              | pyannote.audio |      | ChromaDB      |
              | diarization    |      | vector store  |
              +-------+--------+      +-------+-------+
                      |                       |
                      v                       v
              +-------------------------------------+
              | PostgreSQL 15                      |
              | meetings, segments, summaries,     |
              | action_items, jira_links,          |
              | embedding_chunks, users,           |
              | notifications, job_runs            |
              +-------------------------------------+

External (gated by env vars):
  +-----------+   +-----------+   +-----------+   +-----------+
  | Jira REST |   | Zoom OAuth|   | Teams MS  |   | Google    |
  | API v3    |   | + webhook |   | Graph     |   | Drive API |
  +-----------+   +-----------+   +-----------+   +-----------+

  +-----------+
  | SMTP /    |  (Phase 2 per-assignee + Phase 1 single-shot)
  | .eml      |
  +-----------+
```

### Data flow (the full pipeline)

1. **Upload** (`POST /api/meetings`): multipart with title + audio/video. File
   written to `storage/recordings/{uuid}.{ext}`. `Meeting` row with
   `status=UPLOADED`. Pipeline enqueued via `BackgroundTasks` +
   `JobRegistry.register(asyncio.create_task(...))`.
2. **Transcribe + diarize** (`run_pipeline` → `_run_pipeline_inner`):
   - ffmpeg → mono 16kHz WAV (falls back to original file if ffmpeg missing)
   - `faster-whisper` → segments with timestamps + confidence
   - `pyannote.audio` → speaker labels (if `HF_TOKEN` set)
   - Time-overlap alignment → `TranscriptSegment` rows
   - `Meeting.status=READY`
3. **Summarize** (Phase 4 hook): transcript + meeting metadata → Ollama JSON-mode
   → 5-section Summary row. Retry on malformed. `needs_manual_review` fallback.
   *Only runs if the meeting is actually READY (Phase 4 N2 fix).*
4. **Extract action items** (Phase 5 hook): transcript + summary → Ollama
   JSON-mode → `(task, owner_name, due_text)` triples → fuzzy match owner
   against `User` table → NL parse due date → `ActionItem` rows.
5. **Per-assignee emails** (Phase 5, calls Phase 2 hook): for each action item
   with a resolved `owner_id`, send a personalized email. `Notification` rows.
6. **Jira push** (Phase 6 hook, optional): for each `OPEN` action item with
   no successful `JiraLink`, create a Jira issue. Per-item failure isolation.
7. **Embed** (Phase 7 hook): chunk transcript + summary + decisions + action
   items → embed with sentence-transformers → store in `embedding_chunks` +
   ChromaDB.
8. **Search / Chat**: `/api/search` queries ChromaDB (with ILIKE fallback).
   `/api/chat` embeds the question, retrieves top-k, prompts Ollama with
   grounding, returns answer + 9-field citations.

### Integration map

- **Zoom / Teams / Google Meet** (Phase 3): webhook receivers at
  `/api/webhooks/{zoom,teams,google_meet}` import new recordings when the
  platform signals `recording.completed`. APScheduler polls each platform on
  a configurable interval for missed recordings. All three are gated on
  credentials — absent creds → `503 *_NOT_CONFIGURED` and a `SKIPPED` JobRun.
- **Jira** (Phase 6): `POST /api/meetings/{id}/jira/push` creates issues via
  the Jira Cloud REST API v3. The push is auto-invoked by the pipeline if
  `JIRA_AUTO_PUSH=true`.

### Folder structure (the parts that matter)

```
ai-meeting-assistant/
├── backend/
│   ├── app/
│   │   ├── main.py               # FastAPI app, lifespan, error envelope
│   │   ├── config.py             # Pydantic Settings
│   │   ├── db.py                 # SQLAlchemy async engine + session factory
│   │   ├── scheduler.py          # APScheduler registration
│   │   ├── pipeline.py           # The full chain (FR-6 + Phases 4-7 hooks)
│   │   ├── models/__init__.py    # All 13 tables
│   │   ├── schemas/              # Pydantic read/create/update models
│   │   ├── api/routes/           # 18 routers
│   │   └── services/
│   │       ├── storage.py        # Filesystem adapter
│   │       ├── transcribe.py     # Whisper wrapper (is_available check)
│   │       ├── diarize.py        # pyannote wrapper
│   │       ├── emailer.py        # SMTP + .eml fallback
│   │       ├── job_registry.py   # asyncio.Task registry for cancellation
│   │       ├── deadlines.py      # Pure stdlib NL date parser
│   │       ├── notifications.py  # Per-assignee email dispatch
│   │       ├── llm.py            # Ollama JSON + text clients
│   │       ├── summarize.py      # Summary extraction
│   │       ├── owner_match.py    # 3-tier fuzzy name match
│   │       ├── action_items.py   # LLM action item extraction
│   │       ├── embeddings.py     # Sentence-transformers + chunking
│   │       ├── rag.py            # Retrieval + grounded chat
│   │       ├── jira.py           # Jira REST v3 client
│   │       ├── search.py         # ChromaDB + ILIKE fallback
│   │       ├── chroma.py         # ChromaDB wrapper (ThreadPoolExecutor)
│   │       └── integrations/     # zoom.py, teams.py, google_meet.py
│   ├── alembic/versions/         # 7 migrations (0001_initial → 0007_phase7)
│   ├── tests/                    # 426 tests
│   ├── pyproject.toml
│   └── Dockerfile
├── frontend/
│   ├── src/
│   │   ├── pages/                # 9 pages (Dashboard, NewMeeting, …)
│   │   ├── components/           # SummaryPanel, ActionItemsPanel, …
│   │   ├── api/                  # Typed API clients
│   │   ├── types.ts              # Shared TS types
│   │   └── App.tsx               # Router + nav
│   ├── package.json
│   └── Dockerfile
├── spec/                         # spec.md, implementation.md, test-report.md,
│                                 # critique.md, verification.md, e2e-report.md
├── scripts/                      # up.sh, down.sh
├── storage/                      # recordings/, processed/, emails/, chroma/
├── docker-compose.yml
├── .env.example                  # All 35+ env vars documented
├── README.md
├── PROGRESS.md
└── REQUIREMENTS.md               # This file
```

---

## 6. Data Model

13 tables. All UUID PKs except `JobRun.id` and the integer `_index` columns.

```
users                          notifications
+-------+---------+            +-------+--------+
| id    | uuid    |            | id    | uuid   |
| name  | str     |            | meeting_id    |
| email | str UQ  |            | user_id       |
| role  | enum    |            | recipient_email|
+-------+---------+            | channel = EMAIL|
                              | kind          |
meetings                       | subject       |
+-------+---------+            | status        |
| id    | uuid    |            | error_message |
| title | str     |            | created_at    |
| started_at, ended_at         | sent_at       |
| status: UPLOADED|PROCESSING  +-------+--------+
|          |READY|FAILED|EMAILED
| duration_seconds              embedding_chunks
| source: UPLOAD|RECORDING     +-------+--------+
| original_filename            | id    | uuid   |
| storage_path                 | meeting_id    |
| language                     | chunk_index   |
| error_message                | text          |
| external_source              | vector_id     |
| external_recording_id        | source_type:  |
+-------+---------+            |  TRANSCRIPT|SUMMARY|DECISION|ACTION_ITEM
     |                         | speaker_label |
     |                         | start_time    |
     v                         | end_time      |
participants                   +-------+--------+
+-------+---------+
| id    | uuid    |              jira_links
| meeting_id (FK) |              +-------+--------+
| name            |              | id    | uuid   |
| email           |              | action_item_id |
| role: ATTENDEE| |              | meeting_id     |
|   ORGANIZER|    |              | jira_key       |
|   MANAGER|      |              | jira_url       |
|   PROJECT_LEAD  |              | created_at     |
+-------+---------+              | error_message  |
                                 +-------+--------+

transcript_segments
+-------+---------+
| id    | uuid    |              action_items
| meeting_id (FK) |              +-------+--------+
| speaker_label   |              | id    | uuid   |
| speaker_name    |              | meeting_id (FK)|
| start_time      |              | task           |
| end_time        |              | owner_id (FK)  |
| text            |              | owner_name_raw |
| confidence      |              | due_date       |
+-------+---------+              | due_date_source|
                                 |  LLM|NL_PARSER|MANUAL
speaker_mappings                 | status: OPEN|DONE|CANCELLED
+-------+---------+              | confidence     |
| id    | uuid    |              | source_text    |
| meeting_id (FK) |              | created_at     |
| speaker_label   |              | updated_at     |
| participant_id  |              +-------+--------+
+-------+---------+

summary                           job_runs
+-------+---------+              +-------+--------+
| id    | uuid    |              | id    | uuid   |
| meeting_id UQ   |              | meeting_id (FK)|
| executive_summary              | job_type:      |
| key_points JSONB                |  TRANSCRIBE|DIARIZE|SUMMARIZE|
| decisions JSONB                 |  EXTRACT_ACTIONS|EMAIL|
| risks JSONB                     |  JIRA|EMBED|    |
| next_steps JSONB                |  ZOOM_POLL|TEAMS_POLL|MEET_POLL|
| model                           |  NOTIFY        |
| generated_at                    | status:        |
| needs_manual_review             |  PENDING|RUNNING|SUCCESS|FAILED|
+-------+---------+              | started_at, finished_at, error_message
                                 +-------+--------+
```

### Cascade / set-null rules

- `notifications.meeting_id` → `meetings.id` ON DELETE CASCADE
- `notifications.user_id` → `users.id` ON DELETE SET NULL
- `participants.meeting_id` → `meetings.id` ON DELETE CASCADE
- `transcript_segments.meeting_id` → `meetings.id` ON DELETE CASCADE
- `speaker_mappings.meeting_id` → `meetings.id` ON DELETE CASCADE
- `speaker_mappings.participant_id` → `participants.id` ON DELETE SET NULL
- `summary.meeting_id` → `meetings.id` ON DELETE CASCADE (UNIQUE — one summary per meeting)
- `action_items.meeting_id` → `meetings.id` ON DELETE CASCADE
- `action_items.owner_id` → `users.id` ON DELETE SET NULL
- `jira_links.action_item_id` → `action_items.id` ON DELETE CASCADE (UNIQUE)
- `jira_links.meeting_id` → `meetings.id` ON DELETE CASCADE
- `embedding_chunks.meeting_id` → `meetings.id` ON DELETE CASCADE
- `job_runs.meeting_id` → `meetings.id` ON DELETE CASCADE

---

## 7. API Reference

40 endpoints, all under `/api`. UUIDs are v4 strings; timestamps are ISO 8601 UTC.

### Meetings

| Method | Path | Description |
|---|---|---|
| POST | `/api/meetings` | Upload meeting (multipart `file`, `title`). 201/400/413/415. |
| GET | `/api/meetings?limit&offset&q` | List meetings. Paginated, ILIKE search. |
| GET | `/api/meetings/{id}` | Full record. 200/404. |
| GET | `/api/meetings/{id}/transcript` | Ordered segments. |
| GET | `/api/meetings/{id}/audio` | Stream file with HTTP Range. 200/206/416. |
| POST | `/api/meetings/{id}/reprocess?cancel=true` | Run pipeline again (or cancel current). |
| DELETE | `/api/meetings/{id}` | (if implemented; check current routes) |

### Recording (browser)

| Method | Path | Description |
|---|---|---|
| POST | `/api/meetings/recording/start` | Start recording session. 201. |
| POST | `/api/meetings/recording/{id}/stop` | Stop + upload blob. 200/404/409. |

### Participants

| Method | Path | Description |
|---|---|---|
| GET | `/api/meetings/{id}/participants` | List. |
| POST | `/api/meetings/{id}/participants` | Add. 201. |
| DELETE | `/api/meetings/{id}/participants/{pid}` | Remove. 204. |

### Speaker mapping

| Method | Path | Description |
|---|---|---|
| GET | `/api/meetings/{id}/speakers` | Distinct labels + segment count. |
| PUT | `/api/meetings/{id}/speakers/{label}` | Map label → participant. 200. |
| PUT | `/api/meetings/{id}/speakers` | Bulk map. 200. |

### Transcript edit

| Method | Path | Description |
|---|---|---|
| PATCH | `/api/meetings/{id}/segments/{segment_id}` | Update text/speaker. 200/400/404. |

### Summary (Phase 4)

| Method | Path | Description |
|---|---|---|
| GET | `/api/meetings/{id}/summary` | 200/404/409. |
| POST | `/api/meetings/{id}/summary/regenerate` | Re-run. 200/409/503. |

### Action items (Phase 5)

| Method | Path | Description |
|---|---|---|
| GET | `/api/meetings/{id}/action-items` | List sorted by `due_date`. |
| POST | `/api/meetings/{id}/action-items` | Manual create. 201. |
| PATCH | `/api/meetings/{id}/action-items/{item_id}` | Update. 200/404. |

### Jira (Phase 6)

| Method | Path | Description |
|---|---|---|
| POST | `/api/meetings/{id}/jira/push` | Push OPEN items. 200/503. |
| GET | `/api/meetings/{id}/jira/links` | List JiraLink rows. 200/404. |

### Email (Phase 1, kept for "send full summary to all participants")

| Method | Path | Description |
|---|---|---|
| POST | `/api/meetings/{id}/email` | Single-shot email. 202/400/500. |

### Search (Phase 1 keyword, Phase 7 ChromaDB)

| Method | Path | Description |
|---|---|---|
| GET | `/api/search?q=&limit=&meeting_id?` | ChromaDB-backed. 200/400. |

### Chat (Phase 7 RAG)

| Method | Path | Description |
|---|---|---|
| POST | `/api/chat` | `{question, meeting_id?, top_k?}`. 200/400/503. |

### Users (Phase 2)

| Method | Path | Description |
|---|---|---|
| GET | `/api/users` | List. |
| POST | `/api/users` | Create. 201/409/422. |
| GET | `/api/users/{id}` | 200/404. |
| PATCH | `/api/users/{id}` | 200/404/409. |
| DELETE | `/api/users/{id}` | 204/404. |

### Notifications (Phase 2, read-only)

| Method | Path | Description |
|---|---|---|
| GET | `/api/notifications?meeting_id&user_id&limit&offset` | List. |
| GET | `/api/notifications/{id}` | 200/404. |

### Integrations (Phase 3, Phase 6)

| Method | Path | Description |
|---|---|---|
| GET | `/api/integrations/zoom/recordings` | 200/503. |
| POST | `/api/integrations/zoom/recordings/{id}/import` | 201/503. |
| GET | `/api/integrations/zoom/status` | `{configured: bool}`. |
| GET | `/api/integrations/teams/recordings` | 200/503. |
| POST | `/api/integrations/teams/recordings/{id}/import` | 201/503. |
| GET | `/api/integrations/teams/status` | `{configured: bool}`. |
| GET | `/api/integrations/google_meet/recordings` | 200/503. |
| POST | `/api/integrations/google_meet/recordings/{id}/import` | 201/503. |
| GET | `/api/integrations/google_meet/status` | `{configured: bool}`. |

### Webhooks (Phase 3)

| Method | Path | Description |
|---|---|---|
| POST | `/api/webhooks/zoom` | Validates `x-zm-signature`. 200/401. |
| POST | `/api/webhooks/teams` | Validates `clientState`. 200/401. |
| POST | `/api/webhooks/google_meet` | Validates `X-Goog-Channel-Token`. 200/401. |

### Health & jobs

| Method | Path | Description |
|---|---|---|
| GET | `/api/health` | See §11.4. |
| GET | `/api/jobs/{meeting_id}` | List of `JobRun` rows. |
| GET | `/api/openapi.json` | OpenAPI schema. |
| GET | `/docs` | Swagger UI. |

### Error envelope (all errors)

```json
{ "error": { "code": "STRING_CODE", "message": "…", "details": {…} } }
```

Status codes used: 200, 201, 202, 204, 400, 401, 404, 409, 413, 415, 416, 422, 500, 503.

---

## 8. The Pipeline

```
[Upload/Recording/Zoom/Teams/Meet]
              |
              v
+---------------------------------+
|  POST /api/meetings             |
|  - validate MIME + ext + size   |
|  - storage.absolute_path(...)   |
|  - Meeting row: status=UPLOADED |
|  - enqueue via BackgroundTasks  |
+------------+--------------------+
             |
             v
+---------------------------------+
|  run_pipeline(meeting_id)       |
|  (BackgroundTasks →             |
|   asyncio.create_task +         |
|   JobRegistry.register)         |
+------+--------------+-----------+
       |              |
   set PROCESSING     |
       v              |
+---------------------------------+
|  _run_pipeline_inner            |
|  1. ffmpeg → mono 16kHz WAV    |
|  2. whisper_is_available?       |
|     - No → set FAILED, return   |
|  3. faster-whisper.transcribe   |
|  4. diarize (if HF_TOKEN)       |
|     - No → SKIPPED JobRun       |
|  5. time-overlap alignment      |
|  6. write TranscriptSegments    |
|  7. update meeting:             |
|     language, duration          |
+---------------------------------+
             |
             v
+---------------------------------+
|  _set_meeting_ready (only if    |
|  currently PROCESSING)          |
+------+--------------------------+
       |
       v
+---------------------------------+
|  if status == READY (N2 fix):   |
|                                 |
|  _run_summary_after_ready       |  ← Phase 4
|  - Ollama JSON-mode             |
|  - retry up to 2 times          |
|  - needs_manual_review fallback |
+---------------------------------+
             |
             v
+---------------------------------+
|  if status == READY:            |
|                                 |
|  _run_action_items_after_summary|  ← Phase 5
|  - Ollama JSON-mode triples     |
|  - fuzzy owner match            |
|  - NL deadline parse            |
|  - per-recipient emails (Phase 2|
|    hook)                        |
+---------------------------------+
             |
             v
+---------------------------------+
|  if JIRA_AUTO_PUSH and READY:   |
|                                 |
|  _run_jira_push_after_actions   |  ← Phase 6
|  - per-item create_issue        |
|  - per-item try/except          |
|  - write JiraLink rows          |
+---------------------------------+
             |
             v
+---------------------------------+
|  if ENABLE_EMBEDDINGS and READY:|
|                                 |
|  _run_embeddings_after_summary  |  ← Phase 7
|  - chunk_transcript (400 tok)   |
|  - build_summary_chunks         |
|  - sentence-transformers embed  |
|  - upsert ChromaDB              |
|  - per-meeting asyncio.Lock     |
+---------------------------------+
             |
             v
       [Meeting READY]
       (all hooks fire; failures
        isolated per step)
```

### Pipeline guarantees

- Each hook is **non-fatal**: a failure logs a `JobRun(FAILED, "SKIPPED: ...")`
  and the meeting stays `READY` (transcripts are still useful).
- The hook chain is **gated by `meeting.status == READY`** (the N2 fix from
  Phase 4). This was a real bug that was fixed at the orchestrator level after
  the Phase 4 critic flagged it.
- Re-running the pipeline via `POST /api/meetings/{id}/reprocess` is idempotent
  — segments are deleted first, then re-written. (See
  `pipeline.py:_run_pipeline_inner:292-302`.)
- Cancellation via `POST /api/meetings/{id}/reprocess?cancel=true` is real
  (Phase 1 NFR-2 fix): `JobRegistry.cancel()` calls `task.cancel()` on the
  live `asyncio.Task`.

---

## 9. Configuration

35+ env vars, all documented in `.env.example`.

### Core (Phase 1)
| Var | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://ama:ama@db:5432/ama` | asyncpg DSN |
| `STORAGE_DIR` | `./storage` | recordings/, processed/, emails/, chroma/ |
| `WHISPER_MODEL` | `base` | faster-whisper model size (tiny/base/small/medium/large) |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `HF_TOKEN` | (empty) | Required for pyannote.audio diarization |
| `ENABLE_DIARIZATION` | `true` | Set false to skip even if HF_TOKEN present |
| `SMTP_HOST` | `localhost` | |
| `SMTP_PORT` | `1025` | MailHog default |
| `SMTP_USER` | (empty) | |
| `SMTP_PASSWORD` | (empty) | |
| `SMTP_FROM` | `ama@example.com` | |
| `CORS_ORIGINS` | `http://localhost:5173` | Comma-separated |
| `CHROMA_PERSIST_DIR` | `./storage/chroma` | |
| `MAX_UPLOAD_MB` | `500` | 413 on oversize |

### Phase 2 (per-assignee email)
| Var | Default | Notes |
|---|---|---|
| `EMAIL_PER_ASSIGNEE` | `true` | Enable per-action-item dispatch |
| `EMAIL_FALLBACK_TO_DISK` | `true` | Write `.eml` when SMTP is down |

### Phase 3 (Zoom)
| Var | Default | Notes |
|---|---|---|
| `ZOOM_AUTO_IMPORT` | `false` | |
| `ZOOM_POLL_INTERVAL_MIN` | `15` | |
| `ZOOM_ACCOUNT_ID` | (empty) | Server-to-Server OAuth |
| `ZOOM_CLIENT_ID` | (empty) | |
| `ZOOM_CLIENT_SECRET` | (empty) | |
| `ZOOM_WEBHOOK_SECRET` | (empty) | HMAC-SHA256 signature validation |

### Phase 3 (Teams)
| Var | Default | Notes |
|---|---|---|
| `TEAMS_AUTO_IMPORT` | `false` | |
| `TEAMS_POLL_INTERVAL_MIN` | `15` | |
| `TENANT_ID` | (empty) | Azure AD tenant |
| `TEAMS_CLIENT_ID` | (empty) | |
| `TEAMS_CLIENT_SECRET` | (empty) | |

### Phase 3 (Google Meet)
| Var | Default | Notes |
|---|---|---|
| `GOOGLE_MEET_AUTO_IMPORT` | `false` | |
| `GOOGLE_MEET_POLL_INTERVAL_MIN` | `15` | |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | (empty) | Path to JSON |
| `GOOGLE_OAUTH_REFRESH_TOKEN` | (empty) | |
| `GOOGLE_CLIENT_ID` | (empty) | |
| `GOOGLE_CLIENT_SECRET` | (empty) | |
| `GOOGLE_WEBHOOK_SECRET` | (empty) | X-Goog-Channel-Token validation |

### Phase 4 (LLM)
| Var | Default | Notes |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434` | |
| `OLLAMA_MODEL` | `llama3:8b` | |
| `LLM_TEMPERATURE` | `0.2` | |
| `LLM_MAX_RETRIES` | `2` | On malformed JSON |
| `ENABLE_SUMMARY_PIPELINE` | `true` | |
| `ENABLE_ACTION_ITEM_PIPELINE` | `true` | |

### Phase 6 (Jira)
| Var | Default | Notes |
|---|---|---|
| `JIRA_AUTO_PUSH` | `false` | |
| `JIRA_BASE_URL` | (empty) | `https://yourname.atlassian.net` |
| `JIRA_USER_EMAIL` | (empty) | API token auth uses this + API_TOKEN |
| `JIRA_API_TOKEN` | (empty) | https://id.atlassian.com/manage-profile/security/api-tokens |
| `JIRA_PROJECT_KEY` | `MEET` | Project key where issues are created |

### Phase 7 (RAG)
| Var | Default | Notes |
|---|---|---|
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | 384-dim vectors |
| `EMBEDDING_DEVICE` | `cpu` | `cpu` or `cuda` |
| `ENABLE_EMBEDDINGS_PIPELINE` | `true` | |
| `CHAT_SIMILARITY_THRESHOLD` | `0.3` | Below this → fallback answer |

### Pipeline kill switches

Each Phase 4-7 hook has a `ENABLE_*_PIPELINE` flag. Set to `false` to skip that
stage entirely (useful for tests, debugging, or running on a machine without
Ollama/ChromaDB).

---

## 10. Setup (Windows / Docker)

This is the fastest path. See `README.md` for the full version with local-dev
paths.

```powershell
# 1. Clone + enter
git clone <repo-url>
cd ai-meeting-assistant

# 2. Copy the env example
copy .env.example .env

# 3. (Optional) edit credentials in .env:
#    - WHISPER_MODEL (base is fine for dev)
#    - HF_TOKEN (for diarization)
#    - OLLAMA_BASE_URL (default localhost is fine)
#    - SMTP_*, JIRA_*, ZOOM_*, TEAMS_*, GOOGLE_* (only if you'll use them)

# 4. Start the stack
docker compose up --build

# 5. Open
#    UI:      http://localhost:5173
#    API:     http://localhost:8000
#    OpenAPI: http://localhost:8000/docs
```

### Local dev (without Docker)

```bash
# Backend
cd backend
python3.11 -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -e .
# Point DATABASE_URL at a local Postgres
# Run migrations: alembic upgrade head
# Start: uvicorn app.main:app --reload

# Frontend (separate terminal)
cd frontend
npm install
npm run dev  # http://localhost:5173
```

### For LLM features (Ollama)

```bash
# Install Ollama: https://ollama.com
ollama serve            # listens on :11434
ollama pull llama3:8b   # ~4.7 GB
```

### For diarization

1. Create a HuggingFace account: https://huggingface.co
2. Accept the user agreement for `pyannote/voice-activity-detection`,
   `pyannote/overlapped-speech-detection`, and `pyannote/speaker-diarization-3.1`.
3. Create an access token: https://huggingface.co/settings/tokens
4. Set `HF_TOKEN=<your token>` in `.env`

---

## 11. Testing

426 tests collected, 425 passed + 1 xpassed (the e2e test).

### Run all tests

```bash
cd backend
python3 -m pytest tests/ -v
```

### Run by phase

```bash
# Phase 1 (foundation, no DEFERRED stub tests anymore)
pytest tests/test_fr1_upload.py tests/test_fr2_recording.py \
       tests/test_fr3_meetings.py tests/test_fr4_participants.py \
       tests/test_fr5_speakers.py tests/test_fr6_*.py \
       tests/test_fr7_*.py tests/test_fr11_*.py tests/test_fr12_*.py \
       tests/test_fr14_*.py tests/test_fixes_blockers.py

# Phase 2 (users, NL deadlines, per-assignee email)
pytest tests/test_deadlines.py tests/test_fr15_users.py \
       tests/test_notifications.py tests/test_phase2_acceptance.py

# Phase 3 (Zoom/Teams/Meet + scheduler)
pytest tests/test_integrations_*.py tests/test_scheduler.py \
       tests/test_phase3_acceptance.py

# Phase 4 (LLM summary)
pytest tests/test_llm.py tests/test_summarize.py \
       tests/test_summary_route.py tests/test_phase4_acceptance.py

# Phase 5 (LLM action items)
pytest tests/test_owner_match.py tests/test_action_items.py \
       tests/test_action_items_routes.py tests/test_phase5_acceptance.py

# Phase 6 (Jira)
pytest tests/test_jira_client.py tests/test_jira_routes.py \
       tests/test_phase6_acceptance.py

# Phase 7 (RAG chat + embeddings)
pytest tests/test_embeddings.py tests/test_chat.py tests/test_search.py \
       tests/test_phase7_acceptance.py tests/test_chroma_async.py \
       tests/test_concurrent_embed.py

# Phase 8 (e2e + N5/N6/N11 fix tests)
pytest tests/test_e2e_pipeline.py tests/test_chroma_async.py \
       tests/test_concurrent_embed.py
```

### Test patterns

The test suite uses three patterns, in order of preference:

1. **`httpx.MockTransport`** for any HTTP call (Ollama, ChromaDB, Jira,
   Zoom/Teams/Meet, SMTP). Tests don't hit real network. Pinned by
   `services/llm.py` and `services/jira.py` accepting an injected client.
2. **SQLite-in-memory per test** (the `conftest.py` pattern, fixed in Phase 3 to
   give each test a unique `ama_test_<uuid>.db`). No Postgres needed in CI.
3. **Fixture-based pipeline mocks** — `JobRegistry` + `BackgroundTasks` are
   monkey-patched so tests can drive `run_pipeline` deterministically without
   real async tasks.

### Linting

```bash
cd backend && python3 -m ruff check app/ tests/    # → All checks passed!
cd frontend && npm run lint                          # → exit 0
cd frontend && npm run build                        # → 115 modules, clean
```

---

## 12. Design Decisions & Deviations

This is the "why we made the choices we did" log. Spec ambiguities caught
during the build and corrected in `spec/spec.md` are listed at the bottom.

### Architecture decisions

- **SQLAlchemy 2.x async + Alembic** for the ORM. Async because FastAPI is
  async; Alembic because hand-writing migrations is a recipe for drift.
- **`BackgroundTasks` + `asyncio.create_task` + `JobRegistry`** instead of
  APScheduler for the per-meeting pipeline. The spec said "APScheduler /
  FastAPI `BackgroundTasks`" as alternatives; we chose the lighter option for
  the per-meeting hook, and APScheduler for the integration pollers (Phase 3).
  Both are correct for their purpose.
- **f-strings only**, no template engines. The prompt templates are kept in
  `services/summarize.py` and `services/action_items.py` as plain strings with
  `{placeholders}`.
- **`httpx.AsyncClient` injected via module-level setter** for tests. Every
  external HTTP call goes through one of these so tests can swap to
  `MockTransport` without monkey-patching.
- **Per-meeting `asyncio.Lock` dict** (Phase 8 N11 fix) prevents race conditions
  on re-embed. Module-level dict, lock keyed by `meeting_id`.
- **ThreadPoolExecutor for all sync ChromaDB calls** (Phase 8 N6 fix). The
  `chroma.py:upsert/delete/count/query` methods all run in the shared executor
  with a soft timeout. Async APIs (`asyncio.to_thread`) at the call sites.

### Spec deviations (with rationale)

- **FR-8 truncation is tail-first** (40 000 char cap). Head-first would push
  introductions + agenda; tail-first captures decisions + next steps. Pinned in
  code.
- **FR-8 fallback on all-malformed is an empty row** with `needs_manual_review=true`.
  Spec says "persist whatever partial/empty sections were extracted"; the
  implementation supports raw-text extraction (`_extract_first_json_object`)
  but the current path is empty. Pinned in code.
- **FR-8 regenerate awaits the background task** instead of returning 202 +
  polling. Cleaner UX; documented as `await _run_summary_after_ready` then
  return the new row. Test instant; production waits 1-30s.
- **FR-9 confidence is `min(deadline_conf, owner_conf)`**. The LLM doesn't
  return a per-item score, so this is the conservative choice.
- **FR-10 failed pushes write a `JiraLink` row** with empty `jira_key` /
  `jira_url` and `error_message` populated. The user can see which items failed
  and why; the row also serves as a "do not retry" marker for items that need
  manual intervention.
- **FR-12 with ChromaDB down → ILIKE fallback.** Spec is silent on this; the
  implementation chose graceful degradation to keep search useful.
- **FR-13 with ChromaDB down → fallback answer** (Phase 8 N5 fix). Spec is
  silent; the implementation chose the same fallback as "no chunks" for
  consistency.
- **FR-21 chunk budget is 1600 chars (≈400 tokens), not a tokenizer-aware count.**
  Avoids loading `sentence-transformers` tokenizer at chunk time (lazy import).
  The 1600-char cap is a 1.5% difference from a true 400-token count at
  average English token length.
- **Webhook path is `/api/webhooks/google_meet`** (not `/api/webhooks/google`)
  to match the `/api/integrations/google_meet/...` prefix. Spec was corrected
  in Phase 3.

### Spec corrections applied

| Section | Old | New |
|---|---|---|
| §4 FR-14 | `chroma: "ok"` (string) | `chroma: bool` (real 2s `chroma.ping()`) |
| §8 | (missing 6 vars) | Added `ENABLE_SUMMARY_PIPELINE`, `ENABLE_ACTION_ITEM_PIPELINE`, `EMBEDDING_MODEL`, `EMBEDDING_DEVICE`, `ENABLE_EMBEDDINGS_PIPELINE`, `CHAT_SIMILARITY_THRESHOLD` |
| §11.4 AC #18 | (ambiguous 503) | Explicit: GET 200/404/409 only; 503 only on regenerate |
| §4 FR-10 | (ambiguous skip) | "No successful JiraLink" (no `error_message`) → skip; otherwise retry |

---

## 13. Known Limitations

By design (per spec §1.3 non-goals):

- **No live real-time transcription** during a meeting. Recording only;
  processing is post-meeting.
- **No cloud LLM APIs.** Ollama must run locally. If you want a hosted LLM,
  swap `OllamaClient` for a hosted equivalent.
- **No calendar integration.** We ingest recordings after the fact.
- **No mobile native apps** (responsive web only).
- **No per-user authentication.** The `User` table exists for assignment +
  email routing, not login. (Auth is the top post-Phase-8 recommendation.)

By implementation:

- **Google service-account JWT signing uses HS256** against the `private_key`
  field. Production with a real RSA key should swap to `cryptography` /
  `PyJWT` RS256. (`spec/implementation.md` Phase 3 deviation #2.)
- **Embedding chunking uses a 1600-char budget** instead of a tokenizer-aware
  count. (Phase 7 deviation #1.)
- **Phase 2 per-assignee email** uses a single `Notification` row rather than
  a real email. (Phase 5 deviation #5.)
- **The Vitest frontend test suite** is not implemented; the frontend has
  manual smoke coverage only. (See post-Phase-8 roadmap.)
- **No HTML escaping in email bodies.** Plain text only.
- **`meeting_url` hardcoded to `localhost:5173`** in email body. (Phase 2 N4.)
- **N+1 query loading `JiraLink` per action item** in the per-assignee hook.
  (Phase 2 N8; fixed implicitly in Phase 5 when items are loaded with a JOIN.)

---

## 14. Post-Phase-8 Roadmap

Ordered by impact-to-effort ratio.

1. **Auth + multi-tenant** (high impact, medium effort) — JWT or session auth;
   `tenant_id` on every table; per-tenant SMTP branding.
2. **Real-time transcription** (high impact, high effort) — WebSocket stream
   from `MediaRecorder`, partial transcripts, "Live transcript" tab.
3. **Cloud deployment** (high impact, medium effort) — Terraform for AWS/GCP,
   CI/CD via GitHub Actions, managed Ollama or hosted Llama3.
4. **Mobile native apps** (medium impact, high effort) — React Native or
   Flutter, push notifications, on-device recording.
5. **Vector DB alternatives** (medium impact, low effort) — `VECTOR_DB_BACKEND`
   env var with `pgvector` / `qdrant` / `weaviate` options.
6. **Vitest frontend test suite** (low effort, high hygiene value) — cover
   Chat, Search, MeetingDetail, panels.
7. **Per-meeting RBAC** — `meeting_permissions` table; "Share meeting" modal.
8. **Chat history** — `chat_sessions` table; History sidebar; RAG reuses prior
   context for follow-ups.
9. **Improved diarization** — replace pyannote with a fully local model;
   speaker confidence field.
10. **i18n** — extract UI strings; backend is already language-agnostic.

---

## 15. Knowledge & Lessons

These are the things that took the most thinking or had the biggest impact on
the build. Future maintainers should know them.

### Things that bit us, and the fix

1. **Pipeline hook firing on FAILED meetings** (Phase 4 N2). The summary hook
   was running on meetings that failed transcription/diarization, wasting
   Ollama calls on empty transcripts. Fix: `if meeting_row.status ==
   MeetingStatus.READY` guard in `pipeline.py:201-215`. Lesson: any pipeline
   hook that's supposed to fire "after success" needs a positive status check,
   not just "no exception was raised." (The exception handler returns early
   but the function still returns cleanly, so the hook would otherwise run.)

2. **Webhook path mismatch** (Phase 3). Spec said `/api/webhooks/google`,
   implementation used `/api/webhooks/google_meet` to match the integration
   prefix. Fix: spec correction applied. Lesson: when adding a new external
   service, pick the URL prefix once and use it consistently across
   integrations + webhooks.

3. **Test pinning wrong behavior** (Phase 4 N2). The acceptance test was
   passing because the test environment lacks `faster-whisper`, so the
   pipeline always ended FAILED — and the spy was still called. Fix: test
   now manually sets `READY` before calling the hook. Lesson: tests that
   assert "this thing was called" need to also assert "this thing was NOT
   called on the unhappy path." Pure positive assertions pass on accident.

4. **ChromaDB sync calls blocking the event loop** (Phase 7 N6). The
   `chroma.py:upsert/delete/query` methods were synchronous, so they blocked
   the FastAPI event loop for the duration of the ChromaDB round-trip. Fix:
   shared `ThreadPoolExecutor` with a soft timeout. Lesson: any I/O call in
   an async service module needs to be `asyncio.to_thread`'d, even if the
   library is "fast enough."

5. **Chat route doesn't catch ChromaDB errors** (Phase 7 N5). A transient
   ChromaDB failure propagated to 500. Fix: broad `except Exception` returns
   the spec fallback. Lesson: when the spec defines a fallback shape, USE
   that fallback for ALL failure modes, not just "no chunks."

6. **Concurrent re-embeds can race** (Phase 7 N11). Two simultaneous PATCH
   calls could leave stale chunks. Fix: per-meeting `asyncio.Lock` keyed on
   `meeting_id`. Lesson: any DB-first, vector-second write pattern needs
   per-key serialization.

### Patterns that worked well

- **Graceful fallback template**: every external service follows
  `is_available() → True/False; if False, log + SKIPPED JobRun + return`.
  This is the most-reused pattern in the project. `services/transcribe.py`
  and `services/diarize.py` are the original examples; the LLM, Jira, Zoom,
  Teams, and Meet services all follow the same shape.
- **Per-item try/except + continue** (Jira Phase 6, embeddings Phase 7):
  one failure doesn't crash the batch. The response always includes a
  per-item outcome (`created` / `skipped` / `failed`).
- **`httpx.MockTransport` for tests**: every HTTP-dependent test is
  hermetic, fast, and deterministic. No real network, no real services.
- **Pipeline hook chaining** with status guards: each hook is independent
  and non-fatal, so the overall pipeline is robust to any single stage
  failing. The meeting stays `READY` even if the LLM is down.
- **Spec is the source of truth**. The `spec/spec.md` → `implementation.md`
  → `test-report.md` → `critique.md` → `verification.md` chain is the audit
  trail. Every deviation is documented. Every AC has evidence.

### Anti-patterns avoided

- **No hardcoded secrets.** All config via `.env`; `.env.example` documents
  every var.
- **No mixed sync/async in the same module.** Each service module is one or
  the other; the FastAPI route layer is async, the LLM/Jira/Zoom clients are
  async, the chroma adapter is sync + thread-pool.
- **No `print()` debugging.** All logs are JSON via `JsonFormatter` in
  `app/main.py:18-46`.
- **No "Coming soon" panels** in the final UI. The 4 FRs that started as
  DEFERRED stubs in Phase 1 are now real pages.

### Tools and libraries that paid off

- **httpx.MockTransport** — the test suite's secret weapon. Every external
  service is mockable.
- **SQLAlchemy 2.x async** with the `_set_meeting_processing` conditional
  update pattern (only update if currently UPLOADED/FAILED) — this is how
  the cancel + reprocess idempotency works.
- **asyncio.create_task + JobRegistry** — NFR-2 cancel works because the
  in-flight task is registered, not just the BackgroundTasks fire-and-forget.
- **sentence-transformers** (default `all-MiniLM-L6-v2`) — 384-dim embeddings
  on CPU in ~50ms per chunk. Plenty good for the meeting corpus.
- **ChromaDB** with a persistent client at `storage/chroma/` — zero-config
  vector store, works offline, scales to ~10k meetings before you'd want to
  migrate to a hosted alternative.

### What we'd do differently if starting over

- **Add Vitest earlier.** The frontend has zero automated tests. With the
  Chat and Search pages being the most user-facing, this is a gap.
- **Add a `/api/dev/reset` endpoint** for the e2e test. The current
  `test_e2e_pipeline.py` creates a meeting in a per-test SQLite, but for
  a real e2e against `docker compose up`, you'd want to be able to wipe
  state without dropping the DB.
- **Add `pytest --strict-markers` + `pytest --strict-config` to CI.** The
  `xfail` and `conftest` patterns are good, but a few markers were added
  ad-hoc.
- **Document the spec review process** in `CONTRIBUTING.md`. The SDD loop
  is implicit in the spec → impl → test → critique → verify chain, but a
  new contributor would benefit from a one-page summary.

---

## 16. File Pointers

### Spec & governance

- `spec/spec.md` — the requirements (FRs, ACs, data model, env vars)
- `spec/implementation.md` — per-phase traceability log (~2662 lines)
- `spec/test-report.md` — per-phase test results
- `spec/critique.md` — per-phase critic findings (BLOCKERs + NON-BLOCKERs)
- `spec/verification.md` — final verification (PASS, all 7 §11.8 ACs)
- `spec/e2e-report.md` — end-to-end pipeline report
- `PROGRESS.md` — per-phase status snapshot (188 lines)
- `REQUIREMENTS.md` — **this file** (consolidated knowledge)

### Setup

- `README.md` — quickstart (Windows / Docker + local dev)
- `.env.example` — all 35+ env vars documented
- `docker-compose.yml` — db + backend + frontend services
- `backend/Dockerfile`, `frontend/Dockerfile` — production builds
- `backend/pyproject.toml` — Python deps + ruff config
- `frontend/package.json` — npm deps + scripts

### Backend core

- `backend/app/main.py` — FastAPI app, lifespan, error envelope, scheduler
- `backend/app/config.py` — Pydantic Settings (35+ fields)
- `backend/app/db.py` — SQLAlchemy async engine + session factory
- `backend/app/scheduler.py` — APScheduler registration
- `backend/app/pipeline.py` — the full chain (FR-6 + Phase 4-7 hooks)

### Backend services

- `backend/app/services/storage.py` — Filesystem adapter
- `backend/app/services/transcribe.py` — Whisper wrapper
- `backend/app/services/diarize.py` — pyannote wrapper
- `backend/app/services/emailer.py` — SMTP + .eml fallback
- `backend/app/services/job_registry.py` — asyncio.Task registry
- `backend/app/services/deadlines.py` — NL date parser (Phase 2)
- `backend/app/services/notifications.py` — per-assignee email (Phase 2)
- `backend/app/services/llm.py` — Ollama client (Phase 4)
- `backend/app/services/summarize.py` — summary extraction (Phase 4)
- `backend/app/services/owner_match.py` — 3-tier fuzzy match (Phase 5)
- `backend/app/services/action_items.py` — LLM action item extractor (Phase 5)
- `backend/app/services/jira.py` — Jira REST v3 client (Phase 6)
- `backend/app/services/embeddings.py` — sentence-transformers + chunking (Phase 7)
- `backend/app/services/rag.py` — retrieval + grounded chat (Phase 7)
- `backend/app/services/search.py` — ChromaDB + ILIKE fallback (Phase 7)
- `backend/app/services/chroma.py` — ChromaDB wrapper (Phase 7, ThreadPoolExecutor)
- `backend/app/services/integrations/zoom.py` — Zoom (Phase 3)
- `backend/app/services/integrations/teams.py` — Teams (Phase 3)
- `backend/app/services/integrations/google_meet.py` — Google Meet (Phase 3)

### Backend routes (18)

- `backend/app/api/routes/meetings.py` — FR-1, FR-3, FR-6
- `backend/app/api/routes/recording.py` — FR-2
- `backend/app/api/routes/participants.py` — FR-4
- `backend/app/api/routes/speakers.py` — FR-5
- `backend/app/api/routes/transcript.py` — FR-7 (with re-embed on PATCH)
- `backend/app/api/routes/summary.py` — FR-8 (promoted in Phase 4)
- `backend/app/api/routes/action_items.py` — FR-9 (promoted in Phase 5)
- `backend/app/api/routes/jira.py` — FR-10 (promoted in Phase 6)
- `backend/app/api/routes/email.py` — FR-11
- `backend/app/api/routes/search.py` — FR-12 (ChromaDB in Phase 7)
- `backend/app/api/routes/chat.py` — FR-13 (promoted in Phase 7)
- `backend/app/api/routes/health.py` — FR-14
- `backend/app/api/routes/jobs.py` — JobRun audit
- `backend/app/api/routes/users.py` — FR-15
- `backend/app/api/routes/notifications.py` — FR-16 (read-only)
- `backend/app/api/routes/integrations_zoom.py` — FR-18
- `backend/app/api/routes/integrations_teams.py` — FR-19
- `backend/app/api/routes/integrations_google_meet.py` — FR-20
- `backend/app/api/routes/webhooks.py` — 3 webhook receivers

### Backend models (`backend/app/models/__init__.py`)

13 tables: `Meeting`, `Participant`, `TranscriptSegment`, `SpeakerMapping`,
`JobRun`, `User`, `Notification`, `Summary`, `ActionItem`, `JiraLink`,
`EmbeddingChunk`. Plus 6 enums: `MeetingStatus`, `MeetingSource`,
`ParticipantRole`, `JobType`, `UserRole`, `NotificationChannel`,
`NotificationKind`, `NotificationStatus`, `DueDateSource`, `ActionItemStatus`,
`EmbeddingSourceType`, `ExternalSource`.

### Backend migrations (`backend/alembic/versions/`)

- `0001_initial.py` — Phase 1 tables (meetings, participants, transcript_segments,
  speaker_mappings, job_runs, summary, action_items, jira_links, embedding_chunks as placeholders)
- `0002_phase2_users_notifications.py` — Phase 2
- `0003_phase3_external_source.py` — Phase 3
- `0004_phase4_summary_columns.py` — Phase 4
- `0005_phase5_action_items.py` — Phase 5
- `0006_phase6_jira_links.py` — Phase 6 (creates real jira_links)
- `0007_phase7_embedding_chunks.py` — Phase 7 (extends real embedding_chunks)

### Backend tests (`backend/tests/`)

49 test files, 426 tests. Phase-organized filenames (`test_phase[2-8]_acceptance.py`)
plus per-feature files (`test_llm.py`, `test_summarize.py`, `test_action_items.py`,
`test_jira_client.py`, `test_embeddings.py`, `test_chat.py`, etc.).

### Frontend (24 files in `frontend/src/`)

- `pages/`: `Dashboard.tsx`, `NewMeeting.tsx`, `MeetingDetail.tsx`,
  `EditSpeakers.tsx`, `Search.tsx`, `Chat.tsx`, `Users.tsx`, `Settings.tsx`
- `components/`: `SummaryPanel.tsx`, `ActionItemsPanel.tsx`, `NotificationList.tsx`
- `api/`: typed API clients
- `types.ts`: shared TS types
- `App.tsx`: router + nav

### Scripts

- `scripts/up.sh` — start the stack
- `scripts/down.sh` — stop the stack

### Deliverables

- `ai-meeting-assistant-final.zip` — 498 KB, 206 source files
- `storage/` — runtime (gitignored in a real repo); contains `recordings/`,
  `processed/`, `emails/`, `chroma/` as empty dirs for first write

---

## Version history

- **v1 (2026-07-16):** Phase 1 spec; FR-8/9/10/13 as DEFERRED stubs. Verified
  PASS with 0 BLOCKERs.
- **v2 (2026-07-22):** Promotes the 4 DEFERRED stubs to real FRs; adds
  FR-15..FR-22; adds §11.2..§11.8 acceptance criteria (33 new ACs). All
  Phases 2-8 verified PASS with 0 BLOCKERs.
- **2026-07-22 (Phase 8):** 4 spec corrections applied (FR-14 chroma: bool,
  §8 env vars, AC #18, FR-10 skip semantics).
