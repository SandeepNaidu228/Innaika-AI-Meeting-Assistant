"""Tests for the Gemini HTTP client (switchable LLM provider).

Covers the public surface of :class:`app.services.llm.GeminiClient`:

- Constructor defaults from ``GEMINI_*`` / ``LLM_TEMPERATURE`` settings
  and explicit-argument overrides.
- ``generate_json`` happy path: parses the candidate text as JSON.
- ``generate_json`` request shape: ``POST /models/{model}:generateContent``
  with the API key in the query string, ``contents`` with the user prompt,
  ``systemInstruction`` when a system prompt is given, and
  ``generationConfig.responseMimeType == "application/json"``.
- ``generate_json`` error paths: non-2xx → :class:`OllamaUnavailable`;
  malformed payloads (non-JSON body, missing candidates/content, non-dict
  part, empty text, non-JSON model output, non-object JSON) →
  :class:`OllamaMalformedOutput`; wall-clock timeout →
  :class:`OllamaUnavailable`.
- ``generate_text`` happy path: concatenates the candidate parts (and does
  not request JSON output).
- ``is_available``: 2xx → True, 5xx / network error / missing API key
  → False.
- Module-level ``set_http_client`` injection (parity with OllamaClient).
- The :func:`get_llm_client` factory resolves to :class:`GeminiClient`
  (default) or :class:`OllamaClient` based on ``LLM_PROVIDER``.

We use ``httpx.MockTransport`` to inject an in-memory transport so the
tests do not depend on a live Gemini API.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.config import get_settings
from app.services.llm import (
    GeminiClient,
    OllamaClient,
    OllamaMalformedOutput,
    OllamaUnavailable,
    get_llm_client,
    set_http_client,
)


def _gemini_response(*, parts: list) -> httpx.Response:
    """A 200 Gemini ``generateContent`` response wrapping ``parts``."""
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": parts}}],
        },
    )


def _make_client(
    handler, **kwargs: object
) -> GeminiClient:
    transport = httpx.MockTransport(handler)
    return GeminiClient(
        api_key="test-key",
        base_url="http://mocked-gemini",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
        **kwargs,  # type: ignore[arg-type]
    )


def _capture_request_body(request: httpx.Request) -> dict:
    try:
        return json.loads(request.content)
    except (json.JSONDecodeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Constructor: settings defaults + overrides
# ---------------------------------------------------------------------------


def test_gemini_constructor_reads_settings_defaults(monkeypatch):
    """Without explicit args, the client reads GEMINI_* + LLM_TEMPERATURE."""
    monkeypatch.setenv("GEMINI_API_KEY", "key-from-env")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-env-model")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://env.example/v1beta/")
    monkeypatch.setenv("LLM_TEMPERATURE", "0.33")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    client = GeminiClient()

    assert client.api_key == "key-from-env"
    assert client.model == "gemini-env-model"
    # Trailing slashes are stripped from the base URL.
    assert client.base_url == "https://env.example/v1beta"
    assert client.default_temperature == 0.33
    get_settings.cache_clear()  # type: ignore[attr-defined]


def test_gemini_constructor_explicit_args_win(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "env-key")
    monkeypatch.setenv("GEMINI_MODEL", "env-model")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    client = GeminiClient(
        api_key="explicit",
        model="explicit-model",
        temperature=0.9,
    )

    assert client.api_key == "explicit"
    assert client.model == "explicit-model"
    assert client.default_temperature == 0.9
    get_settings.cache_clear()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# generate_json — happy path + request shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_generate_json_parses_valid_response():
    """A 200 response with a JSON string in the candidate parts is parsed
    to a dict, and the request hits the right URL with the API key."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["key"] = request.url.params["key"]
        captured["body"] = _capture_request_body(request)
        return _gemini_response(parts=[{"text": json.dumps({"ok": True, "n": 3})}])

    client = _make_client(handler)
    result = await client.generate_json(prompt="hello", system="be terse")

    assert result == {"ok": True, "n": 3}
    assert captured["path"] == "/models/test-model:generateContent"
    assert captured["key"] == "test-key"
    body = captured["body"]
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hello"}]}]
    assert body["systemInstruction"] == {"parts": [{"text": "be terse"}]}
    assert body["generationConfig"]["responseMimeType"] == "application/json"


@pytest.mark.asyncio
async def test_gemini_generate_json_uses_settings_default_temperature(monkeypatch):
    monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        return _gemini_response(parts=[{"text": '{"ok": true}'}])

    client = _make_client(handler)  # no explicit temperature
    await client.generate_json(prompt="hi")

    assert captured["body"]["generationConfig"]["temperature"] == 0.7
    get_settings.cache_clear()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_gemini_generate_json_uses_call_temperature_override():
    """An explicit ``temperature`` argument overrides the configured default."""

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        return _gemini_response(parts=[{"text": '{"ok": true}'}])

    client = _make_client(handler, temperature=0.1)
    await client.generate_json(prompt="hi", temperature=0.9)

    assert captured["body"]["generationConfig"]["temperature"] == 0.9


# ---------------------------------------------------------------------------
# generate_json — error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_non_2xx():
    client = _make_client(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(OllamaUnavailable) as exc_info:
        await client.generate_json(prompt="hi")
    assert "500" in str(exc_info.value)


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_network_error():
    """A transport error (e.g. connection refused) surfaces
    ``OllamaUnavailable`` from the POST itself."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _make_client(handler)
    with pytest.raises(OllamaUnavailable):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_non_json_response_body():
    client = _make_client(
        lambda request: httpx.Response(200, content=b"<html>not json")
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_missing_candidates():
    client = _make_client(
        lambda request: httpx.Response(200, json={"candidates": []})
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_missing_content():
    client = _make_client(
        lambda request: httpx.Response(200, json={"candidates": [{}]})
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_non_dict_part():
    """A non-dict ``parts`` element must map to ``OllamaMalformedOutput``
    (not escape as an AttributeError → 500)."""

    client = _make_client(
        lambda request: _gemini_response(parts=["not a dict", {"text": "x"}])
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_empty_text():
    client = _make_client(lambda request: _gemini_response(parts=[{"text": ""}]))
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_on_non_json_model_output():
    client = _make_client(
        lambda request: _gemini_response(parts=[{"text": "not json {"}])
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_gemini_generate_json_raises_when_model_output_not_object():
    """Even when the model output is valid JSON, an array (not a dict) is
    rejected — the summarize/action-items services expect an object."""

    client = _make_client(
        lambda request: _gemini_response(parts=[{"text": "[1, 2]"}])
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


# ---------------------------------------------------------------------------
# generate_text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_generate_text_returns_concatenated_parts():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        return _gemini_response(parts=[{"text": "hello "}, {"text": "world"}])

    client = _make_client(handler)
    text = await client.generate_text(prompt="hi", system="sys")

    assert text == "hello world"
    assert captured["body"]["systemInstruction"] == {"parts": [{"text": "sys"}]}
    # Text mode must NOT request JSON output.
    assert "responseMimeType" not in captured["body"]["generationConfig"]


@pytest.mark.asyncio
async def test_gemini_generate_text_raises_on_non_2xx():
    client = _make_client(lambda request: httpx.Response(503, text="down"))
    with pytest.raises(OllamaUnavailable):
        await client.generate_text(prompt="hi")


# ---------------------------------------------------------------------------
# timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_generate_json_times_out():
    """A wedged connection past the client's wall-clock timeout surfaces
    ``OllamaUnavailable`` (parity with OllamaClient's anti-hang guard)."""

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return _gemini_response(parts=[{"text": '{"ok": true}'}])

    client = _make_client(slow_handler, timeout=0.05)
    with pytest.raises(OllamaUnavailable) as exc_info:
        await client.generate_json(prompt="hi")
    assert "timed out" in str(exc_info.value)


# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_is_available_true_on_200():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["key"] = request.url.params["key"]
        return httpx.Response(200, json={"models": []})

    client = _make_client(handler)
    assert await client.is_available() is True
    assert captured["path"] == "/models"
    assert captured["key"] == "test-key"


@pytest.mark.asyncio
async def test_gemini_is_available_false_on_500():
    client = _make_client(lambda request: httpx.Response(500, text="boom"))
    assert await client.is_available() is False


@pytest.mark.asyncio
async def test_gemini_is_available_false_on_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _make_client(handler)
    assert await client.is_available() is False


@pytest.mark.asyncio
async def test_gemini_is_available_false_without_api_key():
    """With no API key configured the probe returns False without making
    any HTTP request."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("is_available must not send a request without a key")

    transport = httpx.MockTransport(handler)
    client = GeminiClient(
        api_key="",
        base_url="http://mocked-gemini",
        model="m",
        http_client=httpx.AsyncClient(transport=transport),
    )
    assert await client.is_available() is False


# ---------------------------------------------------------------------------
# Module-level injection (set_http_client / get_http_client)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_module_level_set_http_client_is_used_when_constructor_omits():
    """When the constructor is not given a client, the module-level
    singleton (set by ``set_http_client``) is used — parity with
    ``OllamaClient``."""

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return _gemini_response(parts=[{"text": '{"x": 1}'}])

    transport = httpx.MockTransport(handler)
    injected = httpx.AsyncClient(transport=transport)
    set_http_client(injected)
    try:
        client = GeminiClient(api_key="k", base_url="http://mocked-gemini", model="m")
        result = await client.generate_json(prompt="hi")
        assert result == {"x": 1}
        assert captured["path"] == "/models/m:generateContent"
    finally:
        set_http_client(None)
        await injected.aclose()


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Transient-overload retry behavior (HTTP 429/502/503/504)
# ---------------------------------------------------------------------------


def test_gemini_retries_on_503_then_succeeds():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            # Retry-After: 0 keeps the test fast (no real backoff sleep).
            return httpx.Response(
                503, headers={"retry-after": "0"}, json={"error": {}}
            )
        return _gemini_response(parts=[{"text": '{"ok": true}'}])

    client = _make_client(handler, retries=3)
    result = asyncio.run(client.generate_json("do it", temperature=0.0))
    assert result == {"ok": True}
    assert calls["n"] == 3  # initial + 2 retries


def test_gemini_retries_on_429_then_succeeds():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={})
        return _gemini_response(parts=[{"text": "ok"}])

    client = _make_client(handler, retries=2)
    text = asyncio.run(client.generate_text("hi", temperature=0.0))
    assert text == "ok"
    assert calls["n"] == 2


def test_gemini_exhausts_retries_raises_unavailable():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            503, headers={"retry-after": "0"}, json={"error": {}}
        )

    client = _make_client(handler, retries=2)
    with pytest.raises(OllamaUnavailable):
        asyncio.run(client.generate_text("hi", temperature=0.0))
    assert calls["n"] == 3  # initial + max_retries retries, then raise


def test_gemini_does_not_retry_non_transient_status():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "bad key"}})

    client = _make_client(handler, retries=3)
    with pytest.raises(OllamaUnavailable):
        asyncio.run(client.generate_text("hi", temperature=0.0))
    assert calls["n"] == 1  # never retried


def test_gemini_max_retries_defaults_to_settings():
    client = _make_client(
        lambda request: _gemini_response(parts=[{"text": "ok"}]), retries=None
    )
    assert client._max_retries == get_settings().llm_max_retries


def test_gemini_retry_delay_honors_retry_after():
    resp = httpx.Response(503, headers={"retry-after": "2"}, json={})
    assert GeminiClient._retry_delay(1, resp) == 2.0
    assert GeminiClient._retry_delay(1, httpx.Response(503, json={})) > 0


def test_gemini_retry_delay_prefers_body_delay_over_retry_after():
    """Google's ``Retry-After`` header is often 0/1s even when the body
    says tens of seconds — the precise body delay must win."""
    resp = httpx.Response(
        429,
        headers={"retry-after": "1"},
        json={"error": {"message": "Please retry in 30.5s."}},
    )
    assert GeminiClient._retry_delay(1, resp) == 30.5


def test_gemini_retry_delay_parses_body_message():
    """Google's free tier embeds the exact reset time in the error
    message ("Please retry in 19.45s") — the backoff must use it so a
    per-minute quota window is actually cleared."""
    resp = httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "message": (
                    "Quota exceeded for metric: "
                    "generativelanguage.googleapis.com/"
                    "generate_content_free_tier_requests, limit: 20, "
                    "model: gemini-3.5-flash\n"
                    "Please retry in 19.450798683s."
                ),
            }
        },
    )
    delay = GeminiClient._retry_delay(1, resp)
    assert abs(delay - 19.450798683) < 0.01


def test_gemini_retry_delay_parses_details_retry_delay():
    resp = httpx.Response(
        429, json={"error": {"details": [{"retryDelay": "5s"}]}}
    )
    assert GeminiClient._retry_delay(1, resp) == 5.0


def test_gemini_retry_delay_parses_protobuf_seconds_nanos():
    resp = httpx.Response(
        503,
        json={
            "error": {
                "details": [{"retryDelay": {"seconds": 3, "nanos": 500000000}}]
            }
        },
    )
    assert GeminiClient._retry_delay(1, resp) == 3.5


def test_gemini_retry_loop_uses_body_delay():
    """A 429 whose body carries the reset delay is retried after that
    delay, not after the short exponential fallback."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "Please retry in 0.02s."}},
            )
        return _gemini_response(parts=[{"text": "ok"}])

    client = _make_client(handler, retries=2)
    text = asyncio.run(client.generate_text("hi", temperature=0.0))
    assert text == "ok"
    assert calls["n"] == 2


def test_get_llm_client_returns_gemini_when_provider_gemini(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "factory-key")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    client = get_llm_client()

    assert isinstance(client, GeminiClient)
    assert client.api_key == "factory-key"
    get_settings.cache_clear()  # type: ignore[attr-defined]


def test_get_llm_client_returns_ollama_when_provider_ollama(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    client = get_llm_client()

    assert isinstance(client, OllamaClient)
    get_settings.cache_clear()  # type: ignore[attr-defined]


def test_get_llm_client_forwards_kwargs(monkeypatch):
    """Constructor overrides passed to the factory are forwarded to the
    chosen provider's client."""

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    get_settings.cache_clear()  # type: ignore[attr-defined]

    client = get_llm_client(api_key="k", base_url="http://x", model="m")

    assert isinstance(client, GeminiClient)
    assert client.api_key == "k"
    assert client.base_url == "http://x"
    assert client.model == "m"
    get_settings.cache_clear()  # type: ignore[attr-defined]
