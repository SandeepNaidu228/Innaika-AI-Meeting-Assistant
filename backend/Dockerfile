# =============================================================================
# AI Meeting Assistant — backend production image
# Target platform: Hugging Face Spaces (Docker SDK, CPU basic)
#
# SECURITY: this file contains NO secrets. All credentials (HF_TOKEN,
# GEMINI_API_KEY, ADMIN_PASSWORD, SECRET_KEY, ...) MUST be provided through
# the Hugging Face Space "Secrets" mechanism at runtime.
#
# Build locally:
#     docker build -t ai-meeting-assistant-backend ./backend
# Run locally (temporary data dir):
#     docker run --rm -p 7860:7860 ai-meeting-assistant-backend
# =============================================================================
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ffmpeg is required by the audio preprocessing pipeline (mono 16 kHz WAV).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/backend

# Install dependencies from the project's existing dependency declaration
# (pyproject.toml). faster-whisper + pyannote.audio pull in CTranslate2 /
# torch, so this layer is large (~4-6 GB); keep it early for cache reuse.
COPY pyproject.toml ./
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini run_migrations.py init_db.py ./
RUN pip install --no-cache-dir .

# Default persistent-data layout. These mirror the values documented for the
# Hugging Face Space Variables; runtime env vars always override them.
# Absolute paths bypass the app's relative-path anchoring (config.py).
RUN mkdir -p /data/storage/chroma /data/storage/recordings /data/storage/processed /data/storage/emails
ENV DATABASE_URL=sqlite+aiosqlite:////data/local.db \
    STORAGE_DIR=/data/storage \
    CHROMA_PERSIST_DIR=/data/storage/chroma

# Hugging Face Spaces injects $PORT (default 7860 locally).
EXPOSE 7860
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
