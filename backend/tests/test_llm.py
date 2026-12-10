"""Tests for the Ollama HTTP client (Phase 4: FR-8).

Covers the public surface of :class:`app.services.llm.OllamaClient`:

- ``generate_json`` happy path: parses ``response`` field as JSON.
- ``generate_json`` non-2xx → :class:`OllamaUnavailable`.
- ``generate_json`` malformed JSON in ``response`` field →
  :class:`OllamaMalformedOutput`.
- ``generate_json`` uses ``format: "json"`` and the configured
  temperature in the request body.
- ``is_available`` with 200 → True, with 500 → False, with network
  error → False.

We use ``httpx.MockTransport`` to inject a synchronous in-memory
transport so the tests do not depend on a running Ollama server.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.llm import (
    OllamaClient,
    OllamaMalformedOutput,
    OllamaUnavailable,
    set_http_client,
)


def _capture_request_body(request: httpx.Request) -> dict:
    try:
        return json.loads(request.content)
    except (json.JSONDecodeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# generate_json — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_generate_json_parses_valid_response():
    """A 200 response with a JSON string in ``response`` is parsed to a dict."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/generate"
        return httpx.Response(
            200,
            json={
                "response": json.dumps(
                    {"executive_summary": "ok", "key_points": ["a", "b"]}
                ),
                "done": True,
            },
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    set_http_client(None)  # ensure no module-level client leaks in

    result = await client.generate_json(prompt="hello")
    assert result == {"executive_summary": "ok", "key_points": ["a", "b"]}


# ---------------------------------------------------------------------------
# generate_json — non-2xx
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_generate_json_raises_on_non_2xx():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal server error")

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(OllamaUnavailable):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_llm_generate_json_raises_on_404():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(OllamaUnavailable) as exc_info:
        await client.generate_json(prompt="hi")
    assert "404" in str(exc_info.value)


# ---------------------------------------------------------------------------
# generate_json — malformed output
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_generate_json_raises_on_malformed_json_in_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "response": "this is not json at all { broken",
                "done": True,
            },
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_llm_generate_json_raises_on_missing_response_field():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"done": True})

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


@pytest.mark.asyncio
async def test_llm_generate_json_raises_when_response_is_not_object():
    """Even if the response is valid JSON, an array (not a dict) is rejected."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"response": json.dumps(["a", "b", "c"]), "done": True},
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(OllamaMalformedOutput):
        await client.generate_json(prompt="hi")


# ---------------------------------------------------------------------------
# generate_json — request shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_generate_json_sends_format_json_and_temperature():
    """The request must include ``format: "json"``, ``stream: false``,
    the configured model, and the configured temperature."""

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            json={"response": json.dumps({"ok": True}), "done": True},
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="my-model",
        temperature=0.42,
        http_client=httpx.AsyncClient(transport=transport),
    )
    await client.generate_json(prompt="hi", system="be terse")

    assert captured["path"] == "/api/generate"
    body = captured["body"]
    assert body["model"] == "my-model"
    assert body["format"] == "json"
    assert body["stream"] is False
    assert body["options"]["temperature"] == 0.42
    assert body["prompt"] == "hi"
    assert body["system"] == "be terse"


@pytest.mark.asyncio
async def test_llm_generate_json_uses_settings_default_temperature(monkeypatch):
    """When the constructor is called with no explicit temperature, the
    LLM_TEMPERATURE setting is used."""

    monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
    from app.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        return httpx.Response(
            200,
            json={"response": json.dumps({"ok": True}), "done": True},
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="my-model",
        http_client=httpx.AsyncClient(transport=transport),
    )
    await client.generate_json(prompt="hi")

    assert captured["body"]["options"]["temperature"] == 0.7
    get_settings.cache_clear()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_llm_generate_json_uses_call_temperature_override():
    """An explicit ``temperature`` argument overrides the configured default."""

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = _capture_request_body(request)
        return httpx.Response(
            200,
            json={"response": json.dumps({"ok": True}), "done": True},
        )

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="my-model",
        temperature=0.1,
        http_client=httpx.AsyncClient(transport=transport),
    )
    await client.generate_json(prompt="hi", temperature=0.9)

    assert captured["body"]["options"]["temperature"] == 0.9


# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_is_available_true_on_200():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": []})

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="m",
        http_client=httpx.AsyncClient(transport=transport),
    )
    assert await client.is_available() is True


@pytest.mark.asyncio
async def test_llm_is_available_false_on_500():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="oops")

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="m",
        http_client=httpx.AsyncClient(transport=transport),
    )
    assert await client.is_available() is False


@pytest.mark.asyncio
async def test_llm_is_available_false_on_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    transport = httpx.MockTransport(handler)
    client = OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="m",
        http_client=httpx.AsyncClient(transport=transport),
    )
    assert await client.is_available() is False


# ---------------------------------------------------------------------------
# Module-level injection (set_http_client / get_http_client)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_module_level_set_http_client_is_used_when_constructor_omits():
    """When the constructor is not given a client, the module-level
    singleton (set by ``set_http_client``) is used."""

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            json={"response": json.dumps({"x": 1}), "done": True},
        )

    transport = httpx.MockTransport(handler)
    injected = httpx.AsyncClient(transport=transport)
    set_http_client(injected)
    try:
        client = OllamaClient(
            base_url="http://mocked-ollama:11434",
            model="m",
        )
        result = await client.generate_json(prompt="hi")
        assert result == {"x": 1}
        assert captured["path"] == "/api/generate"
    finally:
        set_http_client(None)
        await injected.aclose()
