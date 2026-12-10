"""LLM HTTP clients for LLM-backed features (Phase 4: FR-8).

Public surface
--------------
- :class:`OllamaClient` — thin async wrapper around ``POST /api/generate``
  with a configurable base URL, model, and timeout. Forces ``format: "json"``
  in the request so the model is expected to return a parseable JSON string
  in the response payload.
- :class:`GeminiClient` — async wrapper around the Gemini REST API
  (``POST /models/{model}:generateContent``), matching ``OllamaClient``'s
  public surface. Both providers raise the same exception types, so call
  sites need no provider-specific error handling.
- :func:`get_llm_client` — factory that returns the active provider based
  on ``Settings.llm_provider`` (``"gemini"`` by default, ``"ollama"`` to
  switch back).
- :class:`OllamaUnavailable` — raised when the LLM backend is unreachable
  or returns a non-2xx status. The route layer translates this to
  ``503 OLLAMA_UNAVAILABLE``.
- :class:`OllamaMalformedOutput` — raised when the response is 2xx but the
  model output is not valid JSON. The summarize service retries on this
  exception up to ``LLM_MAX_RETRIES`` times.

Testability
-----------
The module exposes ``get_http_client`` / ``set_http_client`` /
``close_http_client`` helpers so tests can inject a custom
``httpx.AsyncClient`` (typically backed by ``httpx.MockTransport``) into
the module-level singleton. The client constructors also accept an
``http_client`` parameter for instance-level injection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger("ama.services.llm")

# HTTP statuses Gemini may return for transient overload / rate-limit
# conditions ("This model is currently experiencing high demand", quota
# exhaustion). These are safe to retry with backoff; other statuses
# (400 bad request, 401 auth, 404 retired model, ...) are not.
_TRANSIENT_HTTP_CODES: frozenset[int] = frozenset({429, 502, 503, 504})

# Cap the exponential backoff so a pathological stretch of 503s cannot
# stall a pipeline step for minutes: worst case with LLM_MAX_RETRIES=3 is
# ~1.5s + 3s + 6s of sleep before giving up.
_RETRY_BACKOFF_MAX_S: float = 8.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class OllamaError(RuntimeError):
    """Base class for all Ollama client errors."""


class OllamaUnavailable(OllamaError):  # noqa: N818
    """Raised when Ollama is unreachable, times out, or returns non-2xx."""


class OllamaMalformedOutput(OllamaError):  # noqa: N818
    """Raised when Ollama's response is 2xx but the model output is not
    parseable as JSON. The caller may retry.
    """


# ---------------------------------------------------------------------------
# Module-level HTTP client (single instance, allows test injection)
# ---------------------------------------------------------------------------


_http_client: httpx.AsyncClient | None = None


def _build_default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0))


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = _build_default_client()
    return _http_client


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Inject a custom ``httpx.AsyncClient`` (tests). Pass ``None`` to reset."""
    global _http_client
    _http_client = client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class OllamaClient:
    """Async Ollama HTTP client with JSON-mode generation."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        *,
        temperature: float | None = None,
        timeout: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.model = model or settings.ollama_model
        self.default_temperature = (
            temperature if temperature is not None else settings.llm_temperature
        )
        self._timeout = timeout if timeout is not None else settings.ollama_timeout
        self._http_client = http_client

    @property
    def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return get_http_client()

    def _generation_options(self) -> dict[str, Any]:
        """Build the ``options`` block for an Ollama generate request.

        The context window, CPU thread count and output-token cap are
        read from the settings (``OLLAMA_NUM_CTX``, ``OLLAMA_NUM_THREADS``,
        ``OLLAMA_NUM_PREDICT``). ``num_predict`` is the key anti-hang
        control: without it a rambling model can generate for minutes on
        a CPU-only machine, blowing every timeout downstream.
        """
        settings = get_settings()
        options: dict[str, Any] = {
            "temperature": (
                self.default_temperature
            ),
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": settings.ollama_num_predict,
        }
        if settings.ollama_num_threads and settings.ollama_num_threads > 0:
            options["num_threads"] = settings.ollama_num_threads
        return options

    def _generate_url(self) -> str:
        return f"{self.base_url}/api/generate"

    def _tags_url(self) -> str:
        return f"{self.base_url}/api/tags"

    async def generate_json(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /api/generate`` and parse the ``response`` field as JSON."""
        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "options": self._generation_options(),
        }
        if temperature is not None:
            body["options"]["temperature"] = temperature
        if system is not None:
            body["system"] = system

        client = self._client
        try:
            # Belt-and-suspenders: the httpx read timeout alone is not
            # reliable against a wedged Ollama (it can keep the socket
            # alive while generating). ``asyncio.wait_for`` guarantees a
            # hard wall-clock bound so a hung generation can never wedge
            # the pipeline or the auto-finalize scheduler job.
            response = await asyncio.wait_for(
                client.post(
                    self._generate_url(),
                    json=body,
                    timeout=self._timeout,
                ),
                timeout=self._timeout,
            )
        except TimeoutError:
            raise OllamaUnavailable(
                f"Ollama request timed out after {self._timeout}s"
            ) from None
        except asyncio.CancelledError:
            raise OllamaUnavailable(
                "Ollama request was cancelled (timeout)"
            ) from None
        except httpx.HTTPError as exc:
            raise OllamaUnavailable(
                f"Ollama request failed: {exc.__class__.__name__}: {exc}"
            ) from exc

        if response.status_code < 200 or response.status_code >= 300:
            try:
                detail = response.text[:200]
            except Exception:  # noqa: BLE001
                detail = "<unreadable>"
            raise OllamaUnavailable(
                f"Ollama returned HTTP {response.status_code}: {detail}"
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaMalformedOutput(
                f"Ollama response was not valid JSON: {exc}"
            ) from exc

        raw = payload.get("response")
        if not isinstance(raw, str):
            raise OllamaMalformedOutput(
                f"Ollama response field missing or not a string: {type(raw).__name__}"
            )
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaMalformedOutput(
                f"Ollama model output was not valid JSON: {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise OllamaMalformedOutput(
                f"Ollama model output was JSON but not an object: {type(parsed).__name__}"
            )
        return parsed

    async def is_available(self, *, timeout: float = 2.0) -> bool:
        """Ping ``GET /api/tags`` with a short timeout."""
        try:
            response = await self._client.get(
                self._tags_url(),
                timeout=timeout,
            )
        except httpx.HTTPError:
            return False
        except Exception:  # noqa: BLE001
            return False
        return 200 <= response.status_code < 300

    async def generate_text(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
    ) -> str:
        """Call ``POST /api/generate`` and return the ``response`` field
        as a plain string (no JSON parsing).
        """
        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": self._generation_options(),
        }
        if temperature is not None:
            body["options"]["temperature"] = temperature
        if system is not None:
            body["system"] = system

        client = self._client
        try:
            # See ``generate_json``: the wall-clock bound is enforced
            # with ``asyncio.wait_for`` so a wedged Ollama cannot hang
            # the caller indefinitely.
            response = await asyncio.wait_for(
                client.post(
                    self._generate_url(),
                    json=body,
                    timeout=self._timeout,
                ),
                timeout=self._timeout,
            )
        except TimeoutError:
            raise OllamaUnavailable(
                f"Ollama request timed out after {self._timeout}s"
            ) from None
        except asyncio.CancelledError:
            raise OllamaUnavailable(
                "Ollama request was cancelled (timeout)"
            ) from None
        except httpx.HTTPError as exc:
            raise OllamaUnavailable(
                f"Ollama request failed: {exc.__class__.__name__}: {exc}"
            ) from exc

        if response.status_code < 200 or response.status_code >= 300:
            try:
                detail = response.text[:200]
            except Exception:  # noqa: BLE001
                detail = "<unreadable>"
            raise OllamaUnavailable(
                f"Ollama returned HTTP {response.status_code}: {detail}"
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaUnavailable(
                f"Ollama response was not valid JSON: {exc}"
            ) from exc

        raw = payload.get("response")
        if not isinstance(raw, str):
            raise OllamaUnavailable(
                f"Ollama response field missing or not a string: {type(raw).__name__}"
            )
        return raw


# ---------------------------------------------------------------------------
# Gemini client
# ---------------------------------------------------------------------------


class GeminiClient:
    """Async Gemini HTTP client, matching OllamaClient's public surface."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        *,
        temperature: float | None = None,
        timeout: float = 120.0,
        retries: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.gemini_api_key
        self.base_url = (base_url or settings.gemini_base_url).rstrip("/")
        self.model = model or settings.gemini_model
        self.default_temperature = (
            temperature if temperature is not None else settings.llm_temperature
        )
        self._timeout = timeout
        # Transient-overload retries (HTTP 429/502/503/504). Defaults to
        # the shared LLM_MAX_RETRIES setting used by the JSON-retry
        # logic in the summarize service.
        self._max_retries = (
            retries if retries is not None else settings.llm_max_retries
        )
        self._http_client = http_client

    @property
    def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return get_http_client()

    def _generate_url(self) -> str:
        return f"{self.base_url}/models/{self.model}:generateContent?key={self.api_key}"

    @staticmethod
    def _retry_delay(attempt: int, response: httpx.Response) -> float:
        """Backoff for a transient status, honoring the server's suggested
        wait when it provides one.

        ``attempt`` is 1-based (first retry = 1). Resolution order:

        1. The JSON error body. Google's free tier returns the exact
           reset time in ``error.message`` ("Please retry in 19.45s") and
           some overload responses carry ``retryDelay`` in
           ``error.details``; sleeping the suggested delay is the only
           way to actually clear a per-minute quota window. Prefer it
           over ``Retry-After`` — Google's header value is often 0/1s
           even when the body says tens of seconds.
        2. ``Retry-After`` header (seconds).
        3. Exponential backoff with ±50% jitter capped at
           ``_RETRY_BACKOFF_MAX_S`` so bursts of 503s stay bounded.
        """
        body_delay = GeminiClient._body_retry_delay_seconds(response)
        if body_delay is not None:
            return max(0.0, min(body_delay, 60.0))
        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), 60.0))
            except ValueError:
                pass  # HTTP-date format: fall back to exponential
        base = min(2 ** (attempt - 1), _RETRY_BACKOFF_MAX_S)
        return base * (0.5 + random.random() * 0.5)

    @staticmethod
    def _body_retry_delay_seconds(response: httpx.Response) -> float | None:
        """Extract a suggested retry delay (seconds) from a Gemini error body.

        Handles two shapes Google actually returns:

        - ``error.details[].retryDelay`` as ``"19.45s"`` or a protobuf
          ``{"seconds": 19, "nanos": ...}`` object.
        - ``error.message`` text: ``... Please retry in 19.450798683s.``
        """
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            return None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict):
            return None
        details = error.get("details")
        if isinstance(details, list):
            for item in details:
                if not isinstance(item, dict):
                    continue
                delay = item.get("retryDelay") or item.get("retry_delay")
                parsed = GeminiClient._parse_delay_value(delay)
                if parsed is not None:
                    return parsed
        message = error.get("message")
        if isinstance(message, str):
            match = re.search(r"retry\s+in\s+([\d.]+)\s*s", message, re.IGNORECASE)
            if match:
                try:
                    return float(match.group(1))
                except ValueError:
                    pass
        return None

    @staticmethod
    def _parse_delay_value(value: Any) -> float | None:
        """Parse a delay that is a seconds string (``"19.45s"``) or a
        protobuf-style ``{"seconds": N, "nanos": M}`` object."""
        if isinstance(value, str):
            digits = re.sub(r"[^0-9.]", "", value)
            try:
                return float(digits)
            except ValueError:
                return None
        if isinstance(value, dict):
            seconds = value.get("seconds")
            if isinstance(seconds, (int, float)):
                nanos = value.get("nanos")
                if isinstance(nanos, (int, float)):
                    return float(seconds) + float(nanos) / 1e9
                return float(seconds)
        return None

    async def _call(
        self,
        prompt: str,
        system: str | None,
        temperature: float | None,
        *,
        json_mode: bool,
    ) -> str:
        generation_config: dict[str, Any] = {
            "temperature": (
                temperature if temperature is not None else self.default_temperature
            ),
        }
        if json_mode:
            generation_config["responseMimeType"] = "application/json"

        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        if system is not None:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        # Transient-overload retry loop (Google returns 429/503 under
        # high demand). Retrying here means the summarize / action-item
        # / chat steps survive short overload windows instead of
        # surfacing as 503 OLLAMA_UNAVAILABLE to the user.
        attempt = 0
        while True:
            try:
                # Parity with OllamaClient: a hard wall-clock bound so a
                # wedged Gemini connection (socket kept alive while
                # generating) can never hang the pipeline or the
                # auto-finalize scheduler job. ``asyncio.wait_for`` is the
                # same belt-and-suspenders used for Ollama.
                response = await asyncio.wait_for(
                    self._client.post(self._generate_url(), json=body),
                    timeout=self._timeout,
                )
            except TimeoutError:
                raise OllamaUnavailable(
                    f"Gemini request timed out after {self._timeout}s"
                ) from None
            except asyncio.CancelledError:
                raise OllamaUnavailable(
                    "Gemini request was cancelled (timeout)"
                ) from None
            except httpx.HTTPError as exc:
                raise OllamaUnavailable(
                    f"Gemini request failed: {exc.__class__.__name__}: {exc}"
                ) from exc

            if response.status_code < 200 or response.status_code >= 300:
                if (
                    response.status_code in _TRANSIENT_HTTP_CODES
                    and attempt < self._max_retries
                ):
                    attempt += 1
                    delay = self._retry_delay(attempt, response)
                    logger.warning(
                        "gemini.retry",
                        extra={
                            "status": response.status_code,
                            "attempt": attempt,
                            "max_retries": self._max_retries,
                            "delay_s": round(delay, 2),
                        },
                    )
                    await asyncio.sleep(delay)
                    continue
                try:
                    detail = response.text[:200]
                except Exception:  # noqa: BLE001
                    detail = "<unreadable>"
                raise OllamaUnavailable(
                    f"Gemini returned HTTP {response.status_code}: {detail}"
                )
            break

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaMalformedOutput(
                f"Gemini response was not valid JSON: {exc}"
            ) from exc

        try:
            candidates = payload["candidates"]
            parts = candidates[0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise OllamaMalformedOutput(
                f"Gemini response missing expected candidate text: {exc}"
            ) from exc

        if not text:
            raise OllamaMalformedOutput("Gemini returned an empty response")
        return text

    async def generate_json(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        raw = await self._call(prompt, system, temperature, json_mode=True)
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaMalformedOutput(
                f"Gemini model output was not valid JSON: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise OllamaMalformedOutput(
                f"Gemini model output was JSON but not an object: {type(parsed).__name__}"
            )
        return parsed

    async def generate_text(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
    ) -> str:
        return await self._call(prompt, system, temperature, json_mode=False)

    async def is_available(self, *, timeout: float = 2.0) -> bool:
        if not self.api_key:
            return False
        try:
            response = await self._client.get(
                f"{self.base_url}/models?key={self.api_key}",
                timeout=timeout,
            )
        except httpx.HTTPError:
            return False
        except Exception:  # noqa: BLE001
            return False
        return 200 <= response.status_code < 300


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def get_llm_client(**kwargs: Any) -> OllamaClient | GeminiClient:
    """Return the active LLM client based on Settings.llm_provider.

    Any keyword args are forwarded to the chosen client's constructor,
    so existing call sites that pass overrides keep working unchanged.
    """
    settings = get_settings()
    if settings.llm_provider.lower() == "ollama":
        return OllamaClient(**kwargs)
    return GeminiClient(**kwargs)
