"""Shared httpx mock handler for LLM-backed route tests.

The chat / summary / action-item routes build their LLM client through
``get_llm_client()``, which returns either :class:`OllamaClient` or
:class:`GeminiClient` depending on ``LLM_PROVIDER``. Tests that inject a
mock transport via ``set_http_client`` must therefore serve BOTH
providers' request/response shapes so the suite passes under either
provider:

- Ollama probe: ``GET /api/tags``
- Gemini probe: ``GET /models?key=...``
- Ollama call:  ``POST /api/generate`` → ``{"response": text}``
- Gemini call:  ``POST /models/{model}:generateContent`` →
  ``{"candidates": [{"content": {"parts": [{"text": text}]}}]}``

The system + user prompts are captured from the provider-specific body
fields so tests can assert on them regardless of which provider the
route resolved to.
"""

from __future__ import annotations

import json
from typing import Any

import httpx


def build_llm_mock_handler(
    captured: dict[str, Any],
    *,
    answer: str = "Mocked answer.",
):
    """Return an ``httpx.MockTransport`` handler serving both providers.

    Parameters
    ----------
    captured:
        Dict populated with the ``"system"`` / ``"prompt"`` values
        observed in the generation request body, for test assertions.
    answer:
        The canned generation response text.
    """

    def _body(request: httpx.Request) -> dict:
        try:
            return json.loads(request.content)
        except (json.JSONDecodeError, ValueError):
            return {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":generateContent"):
            parsed = _body(request)
            si = parsed.get("systemInstruction") or {}
            si_parts = si.get("parts") or []
            captured["system"] = (
                si_parts[0].get("text")
                if si_parts and isinstance(si_parts[0], dict)
                else None
            )
            contents = parsed.get("contents") or []
            user_parts = (contents[0] if contents else {}).get("parts") or []
            captured["prompt"] = (
                user_parts[0].get("text")
                if user_parts and isinstance(user_parts[0], dict)
                else None
            )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": answer}]}}
                    ]
                },
            )
        if request.url.path == "/api/generate":
            parsed = _body(request)
            captured["system"] = parsed.get("system")
            captured["prompt"] = parsed.get("prompt")
            return httpx.Response(200, json={"response": answer, "done": True})
        # Availability probes: /api/tags (Ollama) and any path ending
        # in /models (Gemini, e.g. /v1beta/models).
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": []})
        return httpx.Response(404, text="not used")

    return handler
