"""Tests for the LLM client anti-wedge hardening.

- ``generate_json`` enforces a hard wall-clock timeout
  (``asyncio.wait_for``) so a hung Ollama can never wedge the pipeline
  or the auto-finalize retry job.
- The request body carries the bounded generation options
  (``num_ctx`` / ``num_predict`` / ``num_threads``) so a rambling model
  cannot generate for minutes on a CPU-only machine.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.services.llm import OllamaClient, OllamaUnavailable


@pytest.mark.asyncio
async def test_generate_json_hard_timeout_kills_hung_ollama():
    """A generation that never responds is aborted at the configured
    wall-clock bound instead of hanging the caller forever."""

    async def _hang(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        await asyncio.sleep(30)
        return httpx.Response(200, json={"response": "{}"})

    transport = httpx.MockTransport(_hang)
    async with httpx.AsyncClient(transport=transport) as client:
        ollama = OllamaClient(
            base_url="http://mocked-ollama:11434",
            http_client=client,
            timeout=0.2,
        )
        start = asyncio.get_running_loop().time()
        with pytest.raises(OllamaUnavailable) as exc_info:
            await ollama.generate_json(prompt="hi")
        elapsed = asyncio.get_running_loop().time() - start
        assert elapsed < 5, f"timeout not enforced (took {elapsed:.1f}s)"
        assert "timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_generate_text_hard_timeout_kills_hung_ollama():
    """``generate_text`` enforces the same wall-clock bound."""

    async def _hang(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        await asyncio.sleep(30)
        return httpx.Response(200, json={"response": "x"})

    transport = httpx.MockTransport(_hang)
    async with httpx.AsyncClient(transport=transport) as client:
        ollama = OllamaClient(
            base_url="http://mocked-ollama:11434",
            http_client=client,
            timeout=0.2,
        )
        start = asyncio.get_running_loop().time()
        with pytest.raises(OllamaUnavailable) as exc_info:
            await ollama.generate_text(prompt="hi")
        elapsed = asyncio.get_running_loop().time() - start
        assert elapsed < 5
        assert "timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_generate_json_sends_bounded_options():
    """The request body carries ``num_ctx`` / ``num_predict`` (and
    ``num_threads`` only when > 0) so output is capped and the
    context window is bounded."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"response": json.dumps({"ok": True})})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        ollama = OllamaClient(
            base_url="http://mocked-ollama:11434",
            http_client=client,
            timeout=5.0,
        )
        result = await ollama.generate_json(prompt="hi")
        assert result == {"ok": True}

    options = captured["body"]["options"]
    assert options["num_ctx"] > 0, "num_ctx must bound the context window"
    assert options["num_predict"] > 0, "num_predict must cap output tokens"
    assert "temperature" in options
