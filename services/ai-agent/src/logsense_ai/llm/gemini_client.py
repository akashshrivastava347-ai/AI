"""Google Gemini adapter for the LLM port.

Talks to the ``generateContent`` REST API with httpx rather than the vendor SDK: the
surface used here is three fields wide, and one fewer dependency is one fewer thing to
pin, audit and upgrade.

Adding this adapter required no change to any call site — which is the whole point of
`llm/base.py`. Extraction, the Copilot and the guardrail neither know nor care which
provider answered.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx
from pydantic import ValidationError

from logsense_ai.config import Settings
from logsense_ai.llm.base import LlmError, LlmResponse, LlmUsage, T, is_permanent_failure

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

_RETRY_NOTE = (
    "Your previous reply was not valid against the schema: {error}\n"
    "Reply again with ONLY a JSON object matching the schema exactly. No prose, no "
    "code fences."
)

# Gemini-specific permanent conditions. "No longer available to new users" is the one
# that matters in practice: Google retires model aliases, and retrying a retired model
# forever is a silent outage.
_GEMINI_PERMANENT_MARKERS = (
    "no longer available",
    "api key not valid",
    "api_key_invalid",
    "permission denied",
    "is not found",
    "not supported",
)


class GeminiLlmClient:
    """Structured-output completion against the Gemini REST API."""

    def __init__(self, settings: Settings) -> None:
        if not settings.llm_api_key:
            raise LlmError(
                "No LLM API key configured. Export LOGSENSE_LLM_API_KEY, or run with "
                "--provider fake to use the deterministic offline adapter.",
                retryable=False,
            )
        self._settings = settings
        self._base_url = (settings.llm_base_url or _DEFAULT_BASE_URL).rstrip("/")
        self._client = httpx.Client(timeout=settings.llm_timeout_seconds)

    def _cost_inr(self, input_tokens: int, output_tokens: int) -> float:
        s = self._settings
        usd = (
            input_tokens / 1_000_000 * s.llm_cost_input_per_mtok_usd
            + output_tokens / 1_000_000 * s.llm_cost_output_per_mtok_usd
        )
        return round(usd * s.usd_to_inr, 6)

    def _post(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        """One request. Raises LlmError, classified retryable or not."""
        url = f"{self._base_url}/models/{model}:generateContent"
        try:
            response = self._client.post(
                url,
                params={"key": self._settings.llm_api_key},
                json=payload,
                headers={"content-type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise LlmError(f"Gemini request failed: {exc}") from exc

        if response.status_code >= 400:
            # Gemini returns a structured error body; prefer its message over the bare
            # status, because "model no longer available" and "high demand" arrive with
            # the same code and need opposite handling.
            try:
                detail = response.json().get("error", {}).get("message", response.text)
            except (ValueError, AttributeError):
                detail = response.text
            permanent = response.status_code in (400, 401, 403, 404) or is_permanent_failure(
                detail, extra_markers=_GEMINI_PERMANENT_MARKERS
            )
            raise LlmError(
                (
                    f"Gemini rejected the request and retrying will not help: {detail}"
                    if permanent
                    else f"Gemini unavailable (HTTP {response.status_code}): {detail}"
                ),
                retryable=not permanent,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise LlmError(f"Gemini returned a non-JSON body: {exc}") from exc

    @staticmethod
    def _extract_text(body: dict[str, Any]) -> str:
        """Pull the model's text out of the candidate structure.

        A candidate can come back with no parts at all — blocked by a safety filter,
        or truncated at the token limit. That is reported as a provider failure rather
        than silently treated as an empty answer.
        """
        candidates = body.get("candidates") or []
        if not candidates:
            feedback = body.get("promptFeedback", {})
            raise LlmError(
                f"Gemini returned no candidates (promptFeedback={feedback})",
                retryable=False,
            )

        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts).strip()
        if not text:
            raise LlmError(
                f"Gemini returned an empty candidate "
                f"(finishReason={candidate.get('finishReason')})",
                retryable=False,
            )
        return text

    def complete_json(
        self,
        *,
        system: str,
        user: str,
        schema: type[T],
        model: str | None = None,
        temperature: float = 0.0,
    ) -> LlmResponse[T]:
        model_name = model or self._settings.llm_model_extract
        contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": user}]}]

        total = LlmUsage(model=model_name, attempts=0)
        last_error: Exception | None = None

        for attempt in range(self._settings.llm_max_retries + 1):
            generation_config: dict[str, Any] = {
                "temperature": temperature,
                # Native JSON mode: far more reliable than asking for JSON in prose.
                "responseMimeType": "application/json",
            }
            if self._settings.llm_thinking_budget is not None:
                # Measured on gemini-3-flash-preview: disabling thinking took one
                # extraction from 13.7s to 9.7s with identical output. Extraction is
                # a transformation, not a deliberation.
                generation_config["thinkingConfig"] = {
                    "thinkingBudget": self._settings.llm_thinking_budget
                }

            payload = {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": contents,
                "generationConfig": generation_config,
            }

            started = time.perf_counter()
            try:
                body = self._post(model_name, payload)
            except LlmError as exc:
                last_error = exc
                total.attempts += 1
                if not exc.retryable:
                    logger.error("Gemini call failed permanently: %s", exc)
                    raise
                logger.warning("Gemini call failed (attempt %s): %s", attempt + 1, exc)
                if attempt < self._settings.llm_max_retries:
                    time.sleep(2**attempt)
                    continue
                raise

            latency_ms = int((time.perf_counter() - started) * 1000)
            usage = body.get("usageMetadata", {})
            in_tok = int(usage.get("promptTokenCount") or 0)
            out_tok = int(usage.get("candidatesTokenCount") or 0)
            total = total + LlmUsage(
                model=model_name,
                input_tokens=in_tok,
                output_tokens=out_tok,
                latency_ms=latency_ms,
                cost_inr=self._cost_inr(in_tok, out_tok),
                attempts=0,
            )
            total.attempts = attempt + 1

            content = self._extract_text(body)
            try:
                parsed = schema.model_validate(json.loads(content))
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = exc
                logger.warning("Gemini returned schema-invalid output (attempt %s)", attempt + 1)
                if attempt < self._settings.llm_max_retries:
                    # A corrective turn, same as the OpenAI adapter: tell the model
                    # what was wrong rather than repeating the identical request.
                    contents = [
                        {"role": "user", "parts": [{"text": user}]},
                        {"role": "model", "parts": [{"text": content}]},
                        {"role": "user", "parts": [{"text": _RETRY_NOTE.format(error=exc)}]},
                    ]
                    continue
                raise LlmError(
                    f"Gemini output failed schema validation after "
                    f"{self._settings.llm_max_retries + 1} attempts: {exc}",
                    retryable=False,
                ) from exc

            return LlmResponse(parsed=parsed, usage=total, raw_text=content)

        raise LlmError(f"Gemini call exhausted retries: {last_error}")
