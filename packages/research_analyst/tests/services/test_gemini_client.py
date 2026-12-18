"""Tests for Google Gemini client, role-client wiring, and eval catalog builder."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from research_analysis_layer.evals.decision_agent_models import (
    CLIENT_BUILDERS,
    CatalogModel,
    is_retryable_transport_error,
)
from research_analysis_layer.services.gemini_client import GeminiReferenceClient
from research_analysis_layer.services.role_clients import _build_gemini


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-carbon:generateContent")
            resp = httpx.Response(self.status_code, text=self.text, request=req)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_gemini_client_formats_request_skips_thought_parts_and_counts_tokens() -> None:
    captured: list[dict[str, Any]] = []

    class FakeHttp:
        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float):
            captured.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return _FakeResponse(
                200,
                {
                    "modelVersion": "gemini-4-carbon-001",
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "internal thought", "thought": True},
                                    {"text": '{"verdicts": [], "scores": []}'},
                                ],
                            },
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 1200,
                        "candidatesTokenCount": 80,
                        "thoughtsTokenCount": 40,
                        "cachedContentTokenCount": 300,
                    },
                },
            )

    client = GeminiReferenceClient(
        api_key="gm-secret",
        sampling_by_model={"gemini-4-carbon": {"temperature": 0.2, "thinking_level": "low"}},
        http_client=FakeHttp(),
    )

    result = client.generate_with_tools(
        system_prompt="You are a blind adjudicator.",
        messages=[
            {"role": "user", "content": '{"session": "s1"}'},
            {"role": "assistant", "content": "ack"},
            {"role": "user", "content": "rule now"},
        ],
        tools=[],
        model="gemini-4-carbon",
        max_tool_calls=0,
        timeout_seconds=90,
    )

    assert len(captured) == 1
    req = captured[0]
    assert req["url"].endswith("/v1beta/models/gemini-4-carbon:generateContent")
    assert req["headers"]["x-goog-api-key"] == "gm-secret"
    assert req["json"]["systemInstruction"] == {
        "parts": [{"text": "You are a blind adjudicator."}]
    }
    assert [c["role"] for c in req["json"]["contents"]] == ["user", "model", "user"]
    assert req["json"]["generationConfig"]["responseMimeType"] == "application/json"
    assert req["json"]["generationConfig"]["temperature"] == pytest.approx(0.2)
    assert req["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}

    assert result.parsed_output == {"verdicts": [], "scores": []}
    assert result.model_used == "gemini-4-carbon-001"
    assert result.stop_reason == "STOP"
    assert result.token_usage.input_tokens == 1200
    assert result.token_usage.output_tokens == 120
    assert result.token_usage.cache_read_input_tokens == 300


def test_gemini_client_rejects_tools_and_unknown_sampling_keys() -> None:
    with pytest.raises(ValueError, match="sampling keys"):
        GeminiReferenceClient(
            api_key="gm-secret",
            sampling_by_model={"gemini-4-carbon": {"bogus": 1}},
        )

    client = GeminiReferenceClient(api_key="gm-secret", http_client=MagicMock())
    with pytest.raises(ValueError, match="must not expose tools"):
        client.generate_with_tools(
            system_prompt="s",
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"name": "research_search"}],
            model="gemini-4-carbon",
        )


def test_gemini_client_logs_http_error_body(caplog: pytest.LogCaptureFixture) -> None:
    class FailingHttp:
        def post(self, url: str, **kwargs: Any):
            return _FakeResponse(404, text='{"error":{"message":"model not found"}}')

    client = GeminiReferenceClient(api_key="gm-secret", http_client=FailingHttp())
    with caplog.at_level("WARNING"):
        with pytest.raises(httpx.HTTPStatusError):
            client.generate_with_tools(
                system_prompt="s",
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                model="gemini-4-carbon",
            )
    assert "model not found" in caplog.text


def test_decision_agent_models_builds_gemini_client_and_classifies_httpx_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gm-eval-key")
    entry = CatalogModel(
        provider="gemini",
        model="gemini-4-carbon",
        model_family="google-gemini",
        input_usd_per_million=1.0,
        output_usd_per_million=5.0,
        pricing_source="test",
        sampling={"temperature": 0.1},
    )
    client = CLIENT_BUILDERS["gemini"](entry)
    assert isinstance(client, GeminiReferenceClient)
    assert client.reference_sampling_for_model("gemini-4-carbon") == {"temperature": 0.1}

    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-carbon:generateContent")
    assert is_retryable_transport_error(
        httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
    ) is True
    assert is_retryable_transport_error(
        httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))
    ) is True
    assert is_retryable_transport_error(
        httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
    ) is False
    assert is_retryable_transport_error(httpx.ReadTimeout("timed out")) is True


def test_role_clients_sets_low_thinking_level_for_gemini_3_and_4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gm-role-key")
    client = _build_gemini(["gemini-3.8-flash", "gemini-4-carbon", "gemini-2.5-flash"])
    assert isinstance(client, GeminiReferenceClient)
    assert client.reference_sampling_for_model("gemini-3.8-flash") == {
        "temperature": 0.2,
        "thinking_level": "low",
    }
    assert client.reference_sampling_for_model("gemini-4-carbon") == {
        "temperature": 0.2,
        "thinking_level": "low",
    }
    assert client.reference_sampling_for_model("gemini-2.5-flash") == {
        "temperature": 0.2,
    }
