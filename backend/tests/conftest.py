import os
import tempfile
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp(prefix="ama-storage-"))
os.environ.setdefault("HF_TOKEN", "")
os.environ.setdefault("ENABLE_DIARIZATION", "false")
# Disable the auto-pipeline in tests so that uploading a meeting does not
# spawn an uncontrolled asyncio task. Tests that need the pipeline to run
# call `run_pipeline` directly or POST to the reprocess endpoint.
os.environ.setdefault("DISABLE_AUTOPIPELINE", "true")
# pydantic-settings precedence is: OS env vars > .env file > defaults.
# A developer's local `.env` often contains real credentials, so tests
# that exercise the "not configured" path would see them (a
# `monkeypatch.delenv` cannot remove a dotenv value â€" pydantic simply
# falls back to the `.env` file). Pin empty/false values up front so
# the suite is hermetic regardless of the local `.env` and can never
# reach the real Jira / Zoom / email services. Tests that need
# credentials configured use `monkeypatch.setenv(...)` + a settings
# cache_clear, which override these values (env vars win over both
# the pin and the dotenv file).
_NEUTRALIZED_ENV = {
    "JIRA_BASE_URL": "",
    "JIRA_USER_EMAIL": "",
    "JIRA_API_TOKEN": "",
    "JIRA_AUTO_PUSH": "false",
    "ZOOM_ACCOUNT_ID": "",
    "ZOOM_CLIENT_ID": "",
    "ZOOM_CLIENT_SECRET": "",
    "ZOOM_WEBHOOK_SECRET": "",
    "ZOOM_AUTO_IMPORT": "false",
    "TENANT_ID": "",
    "TEAMS_CLIENT_ID": "",
    "TEAMS_CLIENT_SECRET": "",
    "TEAMS_AUTO_IMPORT": "false",
    "GOOGLE_SERVICE_ACCOUNT_JSON": "",
    "GOOGLE_OAUTH_REFRESH_TOKEN": "",
    "GOOGLE_CLIENT_ID": "",
    "GOOGLE_CLIENT_SECRET": "",
    "GOOGLE_WEBHOOK_SECRET": "",
    "GOOGLE_MEET_AUTO_IMPORT": "false",
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    "EMAIL_AUTO_SEND": "false",
    # Without this pin, a developer's EMAIL_AUTO_RECIPIENTS override leaks
    # into meeting_email tests (override beats participant emails).
    "EMAIL_AUTO_RECIPIENTS": "",
}
for _key, _value in _NEUTRALIZED_ENV.items():
    os.environ[_key] = _value

# The LLM provider is switchable: default the suite to Ollama (the
# chat-route mocks serve both providers, so either works), but let
# ``LLM_PROVIDER=gemini pytest`` exercise the Gemini client through the
# routes/services end-to-end. A gemini run needs a (fake) key â€" an
# empty key short-circuits ``GeminiClient.is_available`` â€" so we default
# a dummy one only when the provider is gemini; the mock transport
# intercepts the calls, nothing reaches the network.
#
# CAUTION: do NOT export a real ``GEMINI_API_KEY`` for a gemini run â€"
# the unmocked pipeline tests (e.g. ``test_auto_finalize.py``) would
# then hit the live Gemini API (billable, and a 200 instead of the
# "LLM down" path those tests expect).
os.environ.setdefault("LLM_PROVIDER", "ollama")
if os.environ.get("LLM_PROVIDER", "").lower() == "gemini":
    os.environ.setdefault("GEMINI_API_KEY", "test-key")
else:
    os.environ.setdefault("GEMINI_API_KEY", "")

# Admin login gate - test-only credentials (never the real .env password).
os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")

from app.config import get_settings  # noqa: E402
from app.db import Base, set_engine_for_testing  # noqa: E402
from app.main import app  # noqa: E402
from app.services import chroma as chroma_module  # noqa: E402
from app.services import job_registry as job_registry_module  # noqa: E402
from app.services import storage as storage_module  # noqa: E402
from app.services.chroma import ChromaService  # noqa: E402


@pytest_asyncio.fixture
async def engine() -> AsyncEngine:
    # Use a unique DB file per test to avoid the SQLite file-lock race that
    # occurs when multiple test engines in the same pytest session share a
    # single file path. The previous shared-path approach was flaky because
    # the previous test's aiosqlite connections did not always release the
    # file lock before the next fixture's `os.remove` ran.
    test_db_path = os.path.join(
        tempfile.gettempdir(), f"ama_test_{uuid.uuid4().hex}.db"
    )
    eng = create_async_engine(
        f"sqlite+aiosqlite:///{test_db_path}",
        echo=False,
    )
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()
    # Best-effort cleanup; the unique path makes the lock race impossible
    # so this can fail safely.
    if os.path.exists(test_db_path):
        try:
            os.remove(test_db_path)
        except OSError:
            pass


@pytest_asyncio.fixture(autouse=True)
async def _setup_engine(engine: AsyncEngine):
    set_engine_for_testing(engine)
    yield


@pytest.fixture(autouse=True)
def _isolate_settings_cache():
    """Clear the ``get_settings()`` lru_cache before and after every
    test so a test that pins credentials can never leak its values
    into the next test through the cached ``Settings`` instance (the
    per-test helpers also cache_clear, but this makes isolation
    unconditional)."""
    get_settings.cache_clear()  # type: ignore[attr-defined]
    yield
    get_settings.cache_clear()  # type: ignore[attr-defined]


@pytest_asyncio.fixture(autouse=True)
async def _setup_storage():
    storage = storage_module.get_storage()
    await storage.init()
    chroma_module._chroma = ChromaService(get_settings().chroma_path)
    chroma_module._chroma.init()
    yield


@pytest_asyncio.fixture(autouse=True)
async def _reset_job_registry():
    """Reset the global job registry between tests to avoid leaking tasks."""
    job_registry_module.reset_registry()
    yield
    # Await any leftover tasks so we don't leak into the next test.
    import asyncio

    registry = job_registry_module.get_registry()
    pending = [t for t in registry._tasks.values() if not t.done()]
    for t in pending:
        try:
            await asyncio.wait_for(t, timeout=2.0)
        except (TimeoutError, asyncio.CancelledError, Exception):
            pass
    job_registry_module.reset_registry()


@pytest_asyncio.fixture
async def client() -> AsyncClient:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        # Pre-authenticate the shared client so existing functional tests can
        # reach the (now protected) /api/* endpoints without each test
        # re-implementing login. Auth-specific tests use ``unauth_client``.
        settings = get_settings()
        login_resp = await ac.post(
            "/api/auth/login",
            json={"username": settings.admin_username, "password": settings.admin_password},
        )
        assert login_resp.status_code == 200, login_resp.text
        yield ac


@pytest_asyncio.fixture
async def unauth_client() -> AsyncClient:
    """AsyncClient with NO session cookie - for auth/middleware tests."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
