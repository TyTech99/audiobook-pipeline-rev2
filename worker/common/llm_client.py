"""OpenAI-compatible chat client for pipeline LLM calls.

The endpoint is shared and often saturated (one generation slot behind several
callers), so a single slow response must not fail a whole prep job. Requests
retry on *busy* conditions — timeouts, refused/reset connections, HTTP 429 and
503 — with bounded, jittered exponential backoff inside an overall budget.
*Broken* conditions — auth failures, other 4xx, protocol or malformed-response
errors — fail immediately: retrying them only burns the job's wall clock.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """Raised when the inference endpoint rejects a request or returns bad data."""


# Status codes that mean "the server is momentarily unavailable / saturated".
BUSY_STATUS_CODES = frozenset({429, 503})
# A dead socket (refused, host down) rarely heals inside one job, so it gets a
# few quick attempts instead of the full time budget. Read timeouts are
# different: the slot frees, so they may use the whole budget.
MAX_CONNECT_ATTEMPTS = 3


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str = ""
    model: str = ""
    timeout_seconds: float = 120.0
    slots: int = 0
    # Overall wall clock allowed for one chat call, retries included.
    retry_budget_seconds: float = 600.0
    # Exponential backoff: uniform(0, min(cap, initial * 2**n)) per attempt.
    retry_initial_backoff_seconds: float = 2.0
    retry_max_backoff_seconds: float = 30.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip())

    def chat_url(self) -> str:
        root = self.base_url.rstrip("/")
        if root.endswith("/v1"):
            return f"{root}/chat/completions"
        return f"{root}/v1/chat/completions"


def llm_settings_from_mapping(settings: dict | None, environ: dict | None = None) -> LLMSettings:
    """Resolve LLM settings from a flat/nested worker dict and process env."""
    import os

    env = environ if environ is not None else os.environ
    data = settings or {}
    nested_raw = data.get("llm")
    nested = nested_raw if isinstance(nested_raw, dict) else {}

    def first(*values: object, default: str = "") -> str:
        for value in values:
            if value not in (None, ""):
                return str(value)
        return default

    base_url = first(
        data.get("llm_base_url"),
        nested.get("base_url"),
        env.get("LLM_BASE_URL"),
    )
    # Do not fall back to settings["api_key"] (that is the coordinator node key).
    api_key = first(
        data.get("llm_api_key"),
        nested.get("api_key"),
        env.get("LLM_API_KEY"),
    )
    model = first(
        data.get("llm_model"),
        nested.get("model"),
        env.get("LLM_MODEL"),
    )
    timeout_raw = first(
        data.get("llm_timeout_seconds"),
        nested.get("timeout_seconds"),
        env.get("LLM_TIMEOUT_SECONDS"),
        default="120",
    )
    slots_raw = first(
        data.get("llm_slots"),
        nested.get("slots"),
        env.get("LLM_SLOTS"),
        default="0",
    )
    retry_budget_raw = first(
        data.get("llm_retry_budget_seconds"),
        nested.get("retry_budget_seconds"),
        env.get("LLM_RETRY_BUDGET_SECONDS"),
        default="600",
    )
    try:
        timeout = float(timeout_raw or 120)
    except (TypeError, ValueError):
        timeout = 120.0
    try:
        slots = int(slots_raw or 0)
    except (TypeError, ValueError):
        slots = 0
    try:
        retry_budget = float(retry_budget_raw or 600)
    except (TypeError, ValueError):
        retry_budget = 600.0
    return LLMSettings(
        base_url=base_url.strip(),
        api_key=api_key.strip(),
        model=model.strip(),
        timeout_seconds=timeout,
        slots=slots,
        retry_budget_seconds=retry_budget,
    )


def llm_env(settings: LLMSettings) -> dict[str, str]:
    """Environment block injected into worker and recipe containers."""
    return {
        "LLM_BASE_URL": settings.base_url,
        "LLM_API_KEY": settings.api_key,
        "LLM_MODEL": settings.model,
        "LLM_TIMEOUT_SECONDS": str(int(settings.timeout_seconds)),
        "LLM_SLOTS": str(settings.slots),
        "LLM_RETRY_BUDGET_SECONDS": str(int(settings.retry_budget_seconds)),
    }


_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating markdown fences."""
    raw = (text or "").strip()
    if not raw:
        raise LLMError("empty model response")
    candidates = [raw]
    fenced = _JSON_FENCE.search(raw)
    if fenced:
        candidates.insert(0, fenced.group(1))
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])
    last_error: Exception | None = None
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        if isinstance(value, dict):
            return value
    raise LLMError(f"model response is not a JSON object: {last_error}")


def _classify_transport_error(exc: httpx.HTTPError) -> tuple[bool, str, bool]:
    """Return (retryable, label, unreachable) for a transport-level failure."""
    if isinstance(exc, httpx.ConnectTimeout):
        return True, "connect timeout", True
    if isinstance(exc, httpx.TimeoutException):
        return True, "timeout", False
    if isinstance(exc, httpx.ConnectError):
        return True, "connection refused", True
    if isinstance(exc, (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return True, "connection reset", False
    return False, type(exc).__name__, False


def _retry_after_seconds(response: Any) -> float | None:
    headers = getattr(response, "headers", None)
    raw = headers.get("retry-after") if headers is not None else None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


class LLMClient:
    """Minimal chat client against an OpenAI-compatible /v1 endpoint."""

    def __init__(
        self,
        settings: LLMSettings,
        http: httpx.Client | None = None,
        *,
        sleep: Callable[[float], None] | None = None,
    ):
        self.settings = settings
        self.http = http or httpx.Client(timeout=settings.timeout_seconds)
        self._sleep = sleep or time.sleep

    def chat_text(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str:
        """Plain-text chat completion (no JSON response format).

        Used by the OCR cleanup path, which needs raw text back, not a
        JSON object (chat_json enforces response_format json_object).
        """
        return self._chat(
            system=system,
            user=user,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )

    def chat_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        return self._chat(
            system=system,
            user=user,
            temperature=temperature,
            max_tokens=None,
            json_mode=True,
        )

    def _chat(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_tokens: int | None,
        json_mode: bool,
    ) -> Any:
        if not self.settings.configured:
            raise LLMError("LLM_BASE_URL is not set")
        # No model requirement: the endpoint serves whatever it has loaded.

        headers = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"

        body: dict[str, Any] = {
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if self.settings.model:
            body["model"] = self.settings.model
        if max_tokens:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        content = self._post_with_retry(headers=headers, body=body)
        if not json_mode:
            return content
        try:
            return extract_json_object(content)
        except LLMError as exc:
            raise LLMError(
                f"LLM endpoint broken at {self.settings.chat_url()}: {exc}; not retried"
            ) from exc

    def _retry_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Full-jitter exponential backoff, bounded by the configured cap."""
        cap = max(0.0, float(self.settings.retry_max_backoff_seconds))
        base = max(0.0, float(self.settings.retry_initial_backoff_seconds))
        ceiling = min(cap, base * (2 ** max(0, attempt - 1))) if base > 0 else 0.0
        delay = random.uniform(0.0, ceiling) if ceiling > 0 else 0.0
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, cap) if cap > 0 else 0.0

    def _post_with_retry(self, *, headers: dict[str, str], body: dict[str, Any]) -> str:
        url = self.settings.chat_url()
        budget = max(0.0, float(self.settings.retry_budget_seconds))
        started = time.monotonic()
        deadline = started + budget
        attempts = 0
        connect_failures = 0
        failures: dict[str, int] = {}
        last_detail = ""
        last_exc: Exception | None = None

        while True:
            remaining = deadline - time.monotonic()
            if attempts >= 1 and remaining <= 0:
                break
            attempts += 1
            if budget <= 0:
                # A zero budget means "one attempt, no retry", not "no time".
                attempt_timeout = float(self.settings.timeout_seconds)
            else:
                attempt_timeout = max(
                    0.001,
                    min(
                        float(self.settings.timeout_seconds),
                        remaining if remaining > 0 else 0.001,
                    ),
                )
            try:
                response = self.http.post(
                    url, headers=headers, json=body, timeout=attempt_timeout
                )
            except httpx.HTTPError as exc:
                retryable, label, unreachable = _classify_transport_error(exc)
                last_detail = f"{type(exc).__name__}: {exc}"
                last_exc = exc
                if not retryable:
                    raise LLMError(
                        f"LLM endpoint broken at {url}: {last_detail}; not retried"
                    ) from exc
                failures[label] = failures.get(label, 0) + 1
                if unreachable:
                    connect_failures += 1
                    if connect_failures >= MAX_CONNECT_ATTEMPTS:
                        raise LLMError(
                            f"LLM endpoint unreachable at {url}: {connect_failures} "
                            f"connection attempts failed ({last_detail}); retried "
                            f"{self._failures_summary(failures)}"
                        ) from exc
                delay = self._retry_delay(attempts)
                if time.monotonic() + delay >= deadline:
                    break
                logger.warning(
                    "LLM endpoint busy at %s (%s); attempt %d failed, retrying in %.1fs",
                    url, last_detail, attempts, delay,
                )
                self._sleep(delay)
                continue

            if response.status_code < 400:
                return self._content_from_response(response, url)

            last_detail = f"HTTP {response.status_code}: {self._response_excerpt(response)}"
            if response.status_code in BUSY_STATUS_CODES:
                label = f"HTTP {response.status_code}"
                failures[label] = failures.get(label, 0) + 1
                delay = self._retry_delay(attempts, _retry_after_seconds(response))
                if time.monotonic() + delay >= deadline:
                    break
                logger.warning(
                    "LLM endpoint busy at %s (%s); attempt %d failed, retrying in %.1fs",
                    url, last_detail, attempts, delay,
                )
                self._sleep(delay)
                continue

            kind = "authentication failure" if response.status_code in (401, 403) else "client error"
            raise LLMError(f"LLM endpoint broken at {url}: {kind} ({last_detail}); not retried")

        elapsed = time.monotonic() - started
        raise LLMError(
            f"LLM endpoint busy at {url}: gave up after {attempts} attempts in "
            f"{elapsed:.1f}s (retry budget {budget:g}s); retried "
            f"{self._failures_summary(failures)}; last failure: {last_detail}"
        ) from last_exc

    @staticmethod
    def _failures_summary(failures: dict[str, int]) -> str:
        if not failures:
            return "nothing"
        return ", ".join(f"{name} x{count}" for name, count in failures.items())

    @staticmethod
    def _response_excerpt(response: Any) -> str:
        text = getattr(response, "text", "") or ""
        return str(text)[:300]

    def _content_from_response(self, response: Any, url: str) -> str:
        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMError(
                f"LLM endpoint broken at {url}: response was not JSON; not retried"
            ) from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(
                f"LLM endpoint broken at {url}: response missing "
                f"choices[0].message.content; not retried"
            ) from exc
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)
