# Deployment Guide — Free Tier (Vercel + Hugging Face Spaces)

> Status: **deployment configuration prepared** — nothing has been deployed yet.
> This document distinguishes **LOCAL DEVELOPMENT** (the default, unchanged) from
> **PRODUCTION / FREE DEPLOYMENT** (Vercel static frontend + HF Spaces backend).

---

## 1. Architecture

```text
                 GitHub
                   │
          ┌────────┴────────┐
          ▼                 ▼
       Vercel          Hugging Face Space
   React/Vite static      Docker (CPU basic)
          │                 │  uvicorn app.main:app
          │  /api/*         │  FastAPI + APScheduler
          └──── rewrite ───▶│  faster-whisper + pyannote
                            │  ffmpeg preprocessing
                            │  Gemini API (LLM)
                            └───────┬─────────
                              /data │ (persistent volume)
                    ┌───────────────▼────────────┐
                    │ local.db (SQLite)          │
                    │ storage/recordings         │
                    │ storage/processed          │
                    │ storage/emails             │
                    │ storage/chroma (ChromaDB)  │
                    └────────────────────────────┘
```

## 2. Why Vercel

- Free Hobby tier hosts the built React/Vite `dist/` with no cold-start and generous bandwidth.
- A path **rewrite** maps `/api/*` to the backend URL. Because the frontend already uses a
  relative Axios base (`baseURL: '/api'` in `frontend/src/api/client.ts`), the browser sees a
  **same-origin** request → **no CORS preflight** and **zero frontend code changes**.

## 3. Why Hugging Face Spaces

- The only mainstream free host with enough RAM (**16 GB**, CPU basic) to actually run local
  `faster-whisper` transcription and `pyannote.audio` diarization.
- Render's free tier (512 MB) cannot load Whisper; Fly.io/Railway have no meaningful free tier.
- Gemini provides the LLM for free; Ollama remains a **local-development-only** option
  (`LLM_PROVIDER=gemini` in production).

## 4. Backend Docker setup

`backend/Dockerfile` (no secrets inside):

1. `python:3.11-slim`
2. `apt-get install ffmpeg` (audio preprocessing requires it)
3. `pip install .` from the project's existing `backend/pyproject.toml`
4. Copies `app/`, `alembic/`, `alembic.ini`, migration helpers
5. Creates `/data/...` directories and sets absolute-path defaults
6. Runs `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}` (HF injects `$PORT`)

Local build/run:

```powershell
docker build -t ai-meeting-assistant-backend ./backend
docker run --rm -p 7860:7860 ai-meeting-assistant-backend
# smoke test:
curl http://localhost:7860/api/health
```

## 5. Required HF model licenses

Before diarization works, sign in to huggingface.co and **accept the user conditions** on:

- `pyannote/speaker-diarization-3.1`
- `pyannote/segmentation-3.1`

Then create a token (Settings → Access Tokens). Without this step, `HF_TOKEN` authenticates but
model downloads return 401/403 and the pipeline falls back to synthetic single-speaker labels.

## 6. HF Secrets (Space → Settings → Secrets)

| Secret | Notes |
|---|---|
| `HF_TOKEN` | For pyannote model download |
| `GEMINI_API_KEY` | LLM provider |
| `ADMIN_PASSWORD` | Strong random value; empty keeps the login gate shut |
| `SECRET_KEY` | Long random string used to sign session cookies |

Optional (only if that integration is enabled): `JIRA_API_TOKEN`, `SMTP_PASSWORD`,
`ZOOM_CLIENT_SECRET`, `GOOGLE_CLIENT_SECRET`, `TEAMS_CLIENT_SECRET`.

Never commit these values anywhere in the repository.

## 7. HF Variables (non-secret)

```env
DATABASE_URL=sqlite+aiosqlite:////data/local.db
STORAGE_DIR=/data/storage
CHROMA_PERSIST_DIR=/data/storage/chroma

MAX_UPLOAD_MB=200

WHISPER_MODEL=small
WHISPER_DEVICE=cpu
WHISPER_COMPUTE_TYPE=int8
WHISPER_LOCAL_FILES_ONLY=false

ENABLE_DIARIZATION=true
TRANSCRIBE_DIARIZE_CONCURRENT=false
DIARIZATION_MAX_WAIT=600

EMBEDDING_DEVICE=cpu
LLM_PROVIDER=gemini

ZOOM_AUTO_IMPORT=false
TEAMS_AUTO_IMPORT=false
GOOGLE_MEET_AUTO_IMPORT=false
JIRA_AUTO_PUSH=false

EMAIL_AUTO_SEND=false
CORS_ORIGINS=https://<your-vercel-app>.vercel.app
SESSION_COOKIE_SECURE=true
```

All of these are existing `Settings` fields (`backend/app/config.py`) — deployment-time overrides
only; application defaults are unchanged. Absolute paths bypass the relative-path anchoring
validator, which is intentional.

## 8–10. Vercel configuration / API rewrite / CORS

Root-level `vercel.json`:

```json
{ "rewrites": [{ "source": "/api/:path*", "destination": "https://<OWNER>-<SPACE>.hf.space/api/:path*" }] }
```

Replace the placeholder destination in `vercel.json` with the real Space URL once the Space exists.
The frontend needs no changes. Set backend `CORS_ORIGINS=https://<your-vercel-app>.vercel.app` as a
fallback for any direct browser-to-backend calls. No wildcard CORS is used or permitted.

## 11–13. Storage, SQLite limitations, Chroma persistence

- All mutable state lives under `/data`: SQLite DB, recordings, processed audio, emails, Chroma index.
- **Free Spaces storage is ephemeral across rebuilds** (code push, crash-restart). Data usually
  survives plain restarts but this is NOT guaranteed. Do not treat it as durable storage.
- SQLite = single writer: run exactly **one** uvicorn process/replica. Never scale horizontally.
- Chroma persists to `/data/storage/chroma`; reopening works as long as the volume survives.
- Backup strategy is explicitly deferred; copy `/data` elsewhere if the data matters.

## 14–15. Whisper & diarization configuration

- `WHISPER_MODEL=small` (~1.5 GB RAM) instead of the app's `medium` default — override only.
- `WHISPER_LOCAL_FILES_ONLY=false` so models download into a fresh container (or bake models into
  the image later to speed cold starts at the cost of a larger image).
- Diarization runs sequentially after transcription (`TRANSCRIBE_DIARIZE_CONCURRENT=false`) to stay
  memory-safe; peak usage stays well within the 16 GB available.
- `DIARIZATION_MAX_WAIT=600` falls back to synthetic speaker labels instead of hanging.
- `HF_TOKEN` comes from Secrets only — never hardcoded in the repo or image.

## 16. Gemini

`LLM_PROVIDER=gemini` with `GEMINI_API_KEY` from Secrets (free daily quota). Ollama is not part of
production and must not be installed in the image.

## 17. Authentication hardening (production requirements)

```env
ADMIN_PASSWORD=<strong random password>
SECRET_KEY=<long random secret>
SESSION_COOKIE_SECURE=true
```

Development defaults must never be used publicly. Secret values are never printed to logs.

## 18–20. Scheduler, cold starts, upload limits

- APScheduler jobs (Zoom / Teams / Meet polling, auto-finalize) **pause while the Space sleeps**
  (free Spaces sleep after ~48 h without HTTP traffic; wake-up takes ~1–5 min while models reload).
  This is why all auto-import flags ship as `false`.
- First request after sleep is slow (container boot + model load). An external pinger against
  `/api/health` can keep it warm, at the cost of quota.
- `MAX_UPLOAD_MB=200` configures the application limit, but the hosting proxy may impose lower
  practical upload caps. **Large uploads are not guaranteed** — test with real files.

## 21. Smoke tests (post-deploy checklist)

1. `GET https://<space>.hf.space/api/health` → `whisper_available`, `diarization_available` true
2. Frontend loads; login with `ADMIN_PASSWORD` works through the Vercel rewrite
3. Upload a short WAV → transcript + speakers + summary appear
4. Chat/search over that meeting (Chroma round-trip)
5. Restart the Space → verify whether data survived (informs backup decision)
6. Email action items (optional SMTP test)

## 22. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Diarization unavailable in `/api/health` | Missing `HF_TOKEN` or unaccepted pyannote model licenses |
| 401/403 downloading models | Token lacks access or license terms not accepted |
| "Meetings (0)" after restart | Ephemeral volume reset; data was lost (expected on free rebuilds) |
| Slow first request | Cold start after sleep; wait for model reload |
| Upload fails mid-transfer | Hosting proxy body-size cap below `MAX_UPLOAD_MB`; reduce size |
| CORS errors in browser | Rewrite missing/wrong in `vercel.json`, or direct calls without `CORS_ORIGINS` |
| Container OOM | Lower `WHISPER_MODEL` to `base`; keep `TRANSCRIBE_DIARIZE_CONCURRENT=false` |

---

## LOCAL DEVELOPMENT (unchanged)

```powershell
# Backend
cd backend; .venv\Scripts\Activate.ps1
uvicorn app.main:app --reload            # uses backend/.env, ./local.db, ./storage

# Frontend
cd frontend; npm run dev                  # dev proxy forwards /api -> localhost:8000
```

Ollama remains usable locally via `LLM_PROVIDER=ollama`. Production always uses Gemini.

