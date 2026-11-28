"""The Gemini adapter.

Exercised against a stubbed transport. The adapter required no change to any call
site, which is what the provider port exists to guarantee — so these tests focus on
the parts unique to Gemini: its request shape, its error semantics and its usage
accounting.
"""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel

from logsense_ai.config import Settings
from logsense_ai.llm.base import LlmError, is_permanent_failure
from logsense_ai.llm.factory import build_llm_client
from logsense_ai.llm.gemini_client import GeminiLlmClient


class Answer(BaseModel):
    value: int


def _body(text: str, *, prompt_tokens: int = 90, out_tokens: int = 20) -> dict:
    return {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": out_tokens,
        },
    }


def _settings(**kwargs) -> Settings:
    base = {
        "llm_provider": "gemini",
        "llm_api_key": "test-key",
        "llm_model_extract": "gemini-3-flash-preview",
        "llm_max_retries": 2,
    }
    base.update(kwargs)
    return Settings(**base)


def _client(monkeypatch, settings: Settings, responses: list) -> GeminiLlmClient:
    """Build a client whose transport replays the given responses in order."""
    state = {"calls": 0, "payloads": []}

    def _post(self, url, *, params=None, json=None, headers=None):
        state["calls"] += 1
        state["payloads"].append(json)
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, payload = item
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.Client, "post", _post)
    client = GeminiLlmClient(settings)
    client.state = state  # type: ignore[attr-defined]
    return client


# --- happy path ---------------------------------------------------------------------


def test_valid_response_is_parsed_with_usage(monkeypatch) -> None:
    client = _client(monkeypatch, _settings(), [(200, _body(json.dumps({"value": 7})))])

    result = client.complete_json(system="s", user="u", schema=Answer)

    assert result.parsed.value == 7
    assert result.usage.input_tokens == 90
    assert result.usage.output_tokens == 20
    assert result.usage.cost_inr > 0


def test_request_uses_geminis_own_shape(monkeypatch) -> None:
    """system_instruction and native JSON mode, not an OpenAI-style message list."""
    client = _client(monkeypatch, _settings(), [(200, _body(json.dumps({"value": 1})))])
    client.complete_json(system="SYS", user="USR", schema=Answer)

    payload = client.state["payloads"][0]
    assert payload["system_instruction"]["parts"][0]["text"] == "SYS"
    assert payload["contents"][0]["parts"][0]["text"] == "USR"
    assert payload["generationConfig"]["responseMimeType"] == "application/json"


def test_thinking_budget_is_sent_only_when_configured(monkeypatch) -> None:
    """Disabling thinking took one measured extraction from 13.7s to 9.7s."""
    client = _client(monkeypatch, _settings(), [(200, _body(json.dumps({"value": 1})))])
    client.complete_json(system="s", user="u", schema=Answer)
    assert "thinkingConfig" not in client.state["payloads"][0]["generationConfig"]

    client = _client(
        monkeypatch,
        _settings(llm_thinking_budget=0),
        [(200, _body(json.dumps({"value": 1})))],
    )
    client.complete_json(system="s", user="u", schema=Answer)
    config = client.state["payloads"][0]["generationConfig"]
    assert config["thinkingConfig"] == {"thinkingBudget": 0}


# --- schema retry -------------------------------------------------------------------


def test_schema_invalid_output_gets_a_corrective_turn(monkeypatch) -> None:
    client = _client(
        monkeypatch,
        _settings(),
        [(200, _body("not json")), (200, _body(json.dumps({"value": 3})))],
    )

    assert client.complete_json(system="s", user="u", schema=Answer).parsed.value == 3
    assert client.state["calls"] == 2
    # The retry must say what was wrong, not repeat the identical request.
    retry_contents = client.state["payloads"][1]["contents"]
    assert any(
        "not valid against the schema" in part["text"]
        for turn in retry_contents
        for part in turn["parts"]
    )


def test_persistently_invalid_output_raises(monkeypatch) -> None:
    client = _client(monkeypatch, _settings(), [(200, _body("garbage"))] * 3)

    with pytest.raises(LlmError, match="schema validation"):
        client.complete_json(system="s", user="u", schema=Answer)


# --- error semantics ----------------------------------------------------------------


def test_retired_model_is_not_retried(monkeypatch) -> None:
    """Google retires model aliases. Retrying a retired one forever is a silent outage."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    error = {
        "error": {
            "message": "This model models/gemini-2.5-flash is no longer available to new users.",
            "status": "FAILED_PRECONDITION",
        }
    }
    client = _client(monkeypatch, _settings(), [(400, error)] * 3)

    with pytest.raises(LlmError) as excinfo:
        client.complete_json(system="s", user="u", schema=Answer)

    assert excinfo.value.retryable is False
    assert client.state["calls"] == 1
    assert "retrying will not help" in str(excinfo.value)


def test_high_demand_is_retried(monkeypatch) -> None:
    """A 503 from a preview model is transient and worth another attempt."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    error = {"error": {"message": "This model is currently experiencing high demand."}}
    client = _client(
        monkeypatch,
        _settings(),
        [(503, error), (200, _body(json.dumps({"value": 9})))],
    )

    assert client.complete_json(system="s", user="u", schema=Answer).parsed.value == 9
    assert client.state["calls"] == 2


def test_invalid_key_is_permanent(monkeypatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    error = {"error": {"message": "API key not valid. Please pass a valid API key."}}
    client = _client(monkeypatch, _settings(), [(400, error)] * 3)

    with pytest.raises(LlmError) as excinfo:
        client.complete_json(system="s", user="u", schema=Answer)
    assert excinfo.value.retryable is False


def test_empty_candidate_is_reported_not_treated_as_an_answer(monkeypatch) -> None:
    """A safety block or token-limit truncation must not look like a valid reply."""
    blocked = {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]}
    client = _client(monkeypatch, _settings(), [(200, blocked)])

    with pytest.raises(LlmError, match="empty candidate"):
        client.complete_json(system="s", user="u", schema=Answer)


def test_no_candidates_is_reported(monkeypatch) -> None:
    client = _client(
        monkeypatch, _settings(), [(200, {"promptFeedback": {"blockReason": "SAFETY"}})]
    )
    with pytest.raises(LlmError, match="no candidates"):
        client.complete_json(system="s", user="u", schema=Answer)


def test_transport_failure_is_retried(monkeypatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    client = _client(
        monkeypatch,
        _settings(),
        [httpx.ConnectError("reset"), (200, _body(json.dumps({"value": 2})))],
    )
    assert client.complete_json(system="s", user="u", schema=Answer).parsed.value == 2


def test_missing_api_key_fails_fast(monkeypatch) -> None:
    with pytest.raises(LlmError, match="fake"):
        GeminiLlmClient(Settings(llm_provider="gemini", llm_api_key=None))


# --- factory and shared classifier --------------------------------------------------


@pytest.mark.parametrize("name", ["gemini", "google", "GEMINI"])
def test_factory_builds_gemini(name: str) -> None:
    client = build_llm_client(Settings(llm_provider=name, llm_api_key="k"))
    assert isinstance(client, GeminiLlmClient)


def test_unknown_provider_lists_the_supported_ones() -> None:
    with pytest.raises(LlmError, match="openai, gemini, fake"):
        build_llm_client(Settings(llm_provider="bogus"))


@pytest.mark.parametrize(
    ("text", "permanent"),
    [
        ("You have no credits remaining", True),
        ("credit_balance_exhausted", True),
        ("API key not valid", True),
        ("Rate limit reached, please slow down", False),
        ("service temporarily unavailable", False),
    ],
)
def test_shared_failure_classifier(text: str, permanent: bool) -> None:
    """One classifier for every adapter, so one provider's lesson applies to all."""
    assert is_permanent_failure(text) is permanent
