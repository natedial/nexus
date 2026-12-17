"""Single-attempt Google Gemini client for debate adjudication and reference evals.

Calls the Gemini ``generateContent`` REST API directly via ``httpx`` (no extra
SDK dependency). Retries are owned by callers (``RoundExecutor`` or the
reference eval harness) so every external attempt is counted explicitly.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

import httpx

from research_analysis_layer.services.agent_llm_client import (
    AgentCallResult,
    TokenUsage,
    _try_parse_json,
)

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
SUPPORTED_SAMPLING_KEYS = frozenset({"temperature", "thinking_level"})


class GeminiReferenceClient:
    """Tool-free JSON-mode Gemini client implementing ``generate_with_tools``."""

    reference_calls_are_single_attempt = True

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        sampling_by_model: Mapping[str, Mapping[str, Any]] | None = None,
        max_output_tokens: int = 16_000,
        http_client: Any | None = None,
    ) -> None:
        if not (api_key or "").strip() and http_client is None:
            raise ValueError("GeminiReferenceClient requires a non-empty api_key")
        self._api_key = (api_key or "").strip()
        self._base_url = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        self._sampling = {
            model: dict(sampling)
            for model, sampling in (sampling_by_model or {}).items()
        }
        for model, sampling in self._sampling.items():
            unknown = set(sampling) - SUPPORTED_SAMPLING_KEYS
            if unknown:
                raise ValueError(
                    f"Gemini client cannot apply sampling keys {sorted(unknown)} "
                    f"for {model}"
                )
        self._max_output_tokens = max_output_tokens
        self._http_client = http_client

    def reference_sampling_for_model(self, model: str) -> dict[str, Any]:
        return dict(self._sampling.get(model, {}))

    def _build_request_body(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        model: str,
    ) -> dict[str, Any]:
        system_chunks: list[str] = []
        if system_prompt and system_prompt.strip():
            system_chunks.append(system_prompt)

        contents: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user").strip().lower()
            text = _message_text(message.get("content"))
            if not text:
                continue
            if role == "system":
                system_chunks.append(text)
                continue
            gemini_role = "model" if role in {"assistant", "model"} else "user"
            contents.append({"role": gemini_role, "parts": [{"text": text}]})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": "{}"}]})

        gen_config: dict[str, Any] = {
            "responseMimeType": "application/json",
            "maxOutputTokens": self._max_output_tokens,
        }
        sampling = self._sampling.get(model, {})
        if "temperature" in sampling and sampling["temperature"] is not None:
            gen_config["temperature"] = float(sampling["temperature"])
        if sampling.get("thinking_level"):
            gen_config["thinkingConfig"] = {
                "thinkingLevel": str(sampling["thinking_level"])
            }

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_config,
        }
        if system_chunks:
            body["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_chunks)}]
            }
        return body

    def generate_with_tools(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        max_tool_calls: int = 0,
        timeout_seconds: int = 120,
    ) -> AgentCallResult:
        if tools or max_tool_calls:
            raise ValueError("Gemini reference/adjudicator calls must not expose tools")

        url = f"{self._base_url}/v1beta/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }
        body = self._build_request_body(
            system_prompt=system_prompt,
            messages=messages,
            model=model,
        )

        if self._http_client is not None:
            response = self._http_client.post(
                url,
                headers=headers,
                json=body,
                timeout=float(timeout_seconds),
            )
            data = self._parse_response(response, model=model)
        else:
            with httpx.Client(timeout=float(timeout_seconds)) as client:
                response = client.post(url, headers=headers, json=body)
                data = self._parse_response(response, model=model)

        candidates = data.get("candidates") or []
        first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
        parts = (first.get("content") or {}).get("parts") or []
        raw_text = "".join(
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and not part.get("thought")
        )
        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        output_tokens = int(usage.get("candidatesTokenCount") or 0) + int(
            usage.get("thoughtsTokenCount") or 0
        )
        cached_tokens = int(usage.get("cachedContentTokenCount") or 0)

        return AgentCallResult(
            raw_text=raw_text,
            parsed_output=_try_parse_json(raw_text),
            token_usage=TokenUsage(
                input_tokens=prompt_tokens,
                output_tokens=output_tokens,
                cache_read_input_tokens=cached_tokens,
            ),
            model_used=str(data.get("modelVersion") or model),
            stop_reason=str(first.get("finishReason") or ""),
        )

    @staticmethod
    def _parse_response(response: Any, *, model: str) -> dict[str, Any]:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = (exc.response.text or "").strip() if exc.response is not None else ""
            if detail:
                logger.warning(
                    "Gemini HTTP %s (model=%s %s)",
                    exc.response.status_code if exc.response is not None else "?",
                    model,
                    detail[:500],
                )
            raise
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Gemini response was not a JSON object for {model}")
        return payload


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


__all__ = ["DEFAULT_GEMINI_BASE_URL", "GeminiReferenceClient"]
