# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generation through a Portkey gateway (GENERATION_BACKEND=portkey).

Every text generation serve makes through the LLM client goes to Portkey's
OpenAI-compatible ``/chat/completions`` endpoint. What does not move:

* Embeddings stay on Bedrock (inherited from :class:`BedrockLLMClient`).
* Guardrails are applied with Bedrock ``ApplyGuardrail`` on the dedicated Bedrock
  role, before the prompt leaves and after the answer returns, so safety does not
  depend on what the gateway forwards. The verdict goes through the same
  fail-closed classifier as the Converse path.

Streaming is buffered: the answer is screened whole before any of it is released.
``effort``, ``thinking`` and the prompt-cache flags have no OpenAI-compatible
equivalent and are accepted and ignored.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

import boto3
import httpx
import structlog
from botocore.config import Config as BotoConfig
from coa_common.guardrail_metrics import (
    COMPONENT_NL_TO_SPARQL,
    DECISION_MODEL_FILTERED,
    emit_guardrail_decision,
    filter_type_from_assessments,
)

from ..llm_usage import REASON_PROVIDER_ERROR, current_tracker, record_usage
from ..schema_visibility import note_prompt_schema
from .base import (
    STOP_REASON_MAX_TOKENS,
    ContentFilteredError,
    ConverseResult,
    GuardrailBlockedError,
    GuardrailOutcome,
    instrumented,
)
from .bedrock import (
    BedrockLLMClient,
    _classify_guardrail,
    _decision_for,
    _redacted_assessment_actions,
    _rejects_temperature,
)
from .bedrock_role import bedrock_session

logger = structlog.get_logger(__name__)

# OpenAI finish_reason -> the Converse stopReason vocabulary callers already read.
_STOP_REASONS = {"stop": "end_turn", "length": STOP_REASON_MAX_TOKENS, "content_filter": "content_filtered"}
_INTERVENED = (GuardrailOutcome.BLOCKED, GuardrailOutcome.UNKNOWN)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _message_text(content: Any) -> str:
    """Text of an OpenAI message ``content``: a string or a list of content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


class PortkeyLLMClient(BedrockLLMClient):
    """LLM client whose generation goes to Portkey; embeddings and guardrails stay on Bedrock."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        secret_arn: str | None = None,
        provider: str | None = None,
        portkey_config: str | None = None,
        read_timeout_s: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
        secrets_client: Any | None = None,
        guardrail_client: Any | None = None,
        **bedrock_kwargs: Any,
    ) -> None:
        """Configure the gateway; ``bedrock_kwargs`` (model_id, region, ...) go to the Bedrock base.

        Args:
            base_url: Portkey API base, e.g. ``https://api.portkey.ai/v1``.
            api_key: Portkey API key (local runs); deployments use ``secret_arn``.
            secret_arn: Secrets Manager secret holding the key, as a plain string or
                JSON ``{"apiKey", "provider"?, "virtualKey"?, "configId"?}``.
            provider: ``x-portkey-provider`` (a model-catalog slug such as ``@bedrock-eu``).
            portkey_config: ``x-portkey-config`` (a saved config id).
            read_timeout_s: Read timeout for one completion.
            http_client: Injected HTTP client (tests); otherwise one is created on first use.
            secrets_client: Injected Secrets Manager client (tests).
            guardrail_client: Injected bedrock-runtime client for ApplyGuardrail (tests);
                otherwise created on the dedicated Bedrock role.
            **bedrock_kwargs: Passed to :class:`BedrockLLMClient` (model_id, region, ...).
        """
        if not api_key and not secret_arn:
            raise ValueError("Portkey needs api_key or secret_arn")
        super().__init__(**bedrock_kwargs)
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._secret_arn = secret_arn
        self._provider = provider
        self._virtual_key: str | None = None
        self._portkey_config = portkey_config
        self._read_timeout_s = read_timeout_s
        self._http = http_client
        self._owns_http = http_client is None
        self._secrets = secrets_client
        self._guardrail_client = guardrail_client
        self._lock = threading.Lock()

    # ── credentials and transport ─────────────────────────────────────────
    async def _load_secret(self) -> None:
        """Read the key from Secrets Manager with serve's own (runtime) credentials."""
        if self._secrets is None:
            arn_parts = (self._secret_arn or "").split(":")
            self._secrets = boto3.client(
                "secretsmanager",
                # The secret's own Region (from its ARN), which may differ from the model Region.
                region_name=arn_parts[3] if len(arn_parts) > 3 and arn_parts[3] else self._region,
                config=BotoConfig(read_timeout=10, connect_timeout=5, retries={"max_attempts": 2}),
            )
        response = await asyncio.to_thread(self._secrets.get_secret_value, SecretId=self._secret_arn)
        raw = response.get("SecretString", "")
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            values = raw
        if isinstance(values, str):
            values = {"apiKey": values}
        if not isinstance(values, dict) or not values.get("apiKey"):
            raise ValueError("Portkey secret must hold an API key")
        self._api_key = str(values["apiKey"])
        self._provider = self._provider or values.get("provider")
        self._virtual_key = values.get("virtualKey")
        self._portkey_config = self._portkey_config or values.get("configId")

    async def _headers(self) -> dict[str, str]:
        if not self._api_key:
            await self._load_secret()
        headers = {"x-portkey-api-key": self._api_key or "", "x-portkey-trace-id": str(uuid.uuid4())}
        if self._provider:
            headers["x-portkey-provider"] = self._provider
        if self._virtual_key:
            headers["x-portkey-virtual-key"] = self._virtual_key
        if self._portkey_config:
            headers["x-portkey-config"] = self._portkey_config
        return headers

    def _http_client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self._base_url, timeout=httpx.Timeout(self._read_timeout_s, connect=10.0)
            )
        return self._http

    async def _chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST one chat completion; a 401 on a secret-held key re-reads the secret once (rotation)."""
        for attempt in (1, 2):
            response = await self._http_client().post("/chat/completions", headers=await self._headers(), json=payload)
            if response.status_code == 401 and self._secret_arn and attempt == 1:
                self._api_key = None
                continue
            if response.is_error:
                # Never log the body: it can echo the prompt.
                logger.error("portkey_request_failed", status_code=response.status_code, model=payload["model"])
                response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Portkey response was not a JSON object")
            return body
        raise AssertionError("unreachable")

    # ── guardrails ────────────────────────────────────────────────────────
    def _apply_guardrail_sync(self, text: str, guardrail_id: str, source: Literal["INPUT", "OUTPUT"]) -> Any:
        with self._lock:
            if self._guardrail_client is None:
                self._guardrail_client = bedrock_session(self._region).client(
                    "bedrock-runtime",
                    region_name=self._region,
                    config=BotoConfig(read_timeout=10, connect_timeout=5, retries={"max_attempts": 2}),
                )
        return self._guardrail_client.apply_guardrail(
            guardrailIdentifier=guardrail_id,
            guardrailVersion=self._guardrail_version,
            source=source,
            content=[{"text": {"text": text}}],
            outputScope="FULL",
        )

    async def _screen(
        self, text: str, guardrail_id: str, source: Literal["INPUT", "OUTPUT"]
    ) -> tuple[str, GuardrailOutcome, list[dict[str, Any]]]:
        """Screen ``text``; returns the text to use, the outcome and the assessments.

        The ApplyGuardrail assessments are put in the Converse trace shape so the
        Converse path's classifier decides: an unreadable verdict is UNKNOWN, never NONE.
        """
        if not text:
            return text, GuardrailOutcome.NONE, []
        response = await asyncio.to_thread(self._apply_guardrail_sync, text, guardrail_id, source)
        assessments = [a for a in response.get("assessments") or [] if isinstance(a, dict)]
        side = "inputAssessment" if source == "INPUT" else "outputAssessments"
        intervened = response.get("action") == "GUARDRAIL_INTERVENED"
        outcome = _classify_guardrail(
            "guardrail_intervened" if intervened else "end_turn", {side: {guardrail_id: assessments}}
        )
        if outcome is GuardrailOutcome.NONE:
            return text, outcome, assessments
        replacement = _message_text(
            [{"text": o.get("text")} for o in response.get("outputs") or [] if isinstance(o, dict)]
        )
        if outcome is GuardrailOutcome.ANONYMIZED and not replacement:
            outcome = GuardrailOutcome.UNKNOWN  # masked, but no masked text came back: fail closed
        logger.info(
            "guardrail_trace",
            outcome=outcome.value,
            source=source,
            actions=_redacted_assessment_actions({side: {guardrail_id: assessments}}),
        )
        return ("" if outcome is GuardrailOutcome.UNKNOWN else replacement), outcome, assessments

    # ── generation ────────────────────────────────────────────────────────
    @instrumented("portkey")
    async def converse(
        self,
        prompt: str,
        *,
        system: str | None = None,
        guardrail_id: str | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,
        guard_content: str | None = None,
        model_id: str | None = None,
        effort: str | None = None,
        thinking: bool | None = None,
        cache_system: bool = False,
        cache_prompt: bool = False,
    ) -> ConverseResult:
        """Same contract as :meth:`BedrockLLMClient.converse`, generated through Portkey."""
        model = self._effective_model_id(model_id)
        note_prompt_schema(prompt, system, guard_content)
        started = time.monotonic()
        assessments: list[dict[str, Any]] = []
        outcome = GuardrailOutcome.NONE

        def _emit(decision_outcome: GuardrailOutcome, *, model_filtered: bool = False) -> None:
            # One decision per call, as on the Converse path.
            if guardrail_id:
                emit_guardrail_decision(
                    component=COMPONENT_NL_TO_SPARQL,
                    blocked=decision_outcome is GuardrailOutcome.BLOCKED,
                    latency_ms=(time.monotonic() - started) * 1000,
                    filter_type=filter_type_from_assessments(assessments),
                    transport="emf",
                    decision=DECISION_MODEL_FILTERED if model_filtered else _decision_for(decision_outcome),
                )

        # Input: like a guardContent block, only guard_content is screened when given.
        screened = guard_content if guard_content is not None else prompt
        if guardrail_id:
            screened, outcome, found = await self._screen(screened, guardrail_id, "INPUT")
            assessments.extend(found)
            if outcome in _INTERVENED:
                _emit(outcome)
                return ConverseResult(text=screened, outcome=outcome, stop_reason="guardrail_intervened")
        parts = [prompt, screened] if guard_content is not None else [screened]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": [{"type": "text", "text": p} for p in parts if p]})
        payload: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None and not _rejects_temperature(model):
            payload["temperature"] = temperature

        tracker = current_tracker()
        handle = tracker.register_call("converse", model) if tracker is not None else None
        try:
            body = await self._chat(payload)
        except BaseException:  # includes cancellation: the call's usage is then unknown
            if tracker is not None and handle is not None:
                tracker.fail_call(handle, REASON_PROVIDER_ERROR)
            raise
        if tracker is not None and handle is not None:
            usage = _as_dict(body.get("usage"))
            record_usage(
                tracker,
                handle,
                {"inputTokens": usage.get("prompt_tokens"), "outputTokens": usage.get("completion_tokens")}
                if "prompt_tokens" in usage and "completion_tokens" in usage
                else None,
            )

        choices = body.get("choices") or []
        choice = _as_dict(choices[0] if choices else None)
        finish = str(choice.get("finish_reason") or "")
        stop_reason = _STOP_REASONS.get(finish, finish)
        message = _as_dict(choice.get("message"))
        text = _message_text(message.get("content"))
        if not text:
            _emit(outcome, model_filtered=stop_reason == "content_filtered")
            if stop_reason == "content_filtered" or message.get("refusal"):
                raise ContentFilteredError(f"Model filtered its own output: stopReason={stop_reason}")
            raise ValueError(f"No text content in Portkey response: stopReason={stop_reason}")
        if stop_reason == STOP_REASON_MAX_TOKENS:
            logger.warning("portkey_output_truncated", model=model, max_tokens=max_tokens, text_chars=len(text))

        if guardrail_id:
            text, out_outcome, found = await self._screen(text, guardrail_id, "OUTPUT")
            assessments.extend(found)
            if out_outcome is not GuardrailOutcome.NONE:
                outcome = out_outcome
            if out_outcome in _INTERVENED:
                stop_reason = "guardrail_intervened"
        _emit(outcome, model_filtered=stop_reason == "content_filtered")
        return ConverseResult(text=text, outcome=outcome, stop_reason=stop_reason)

    async def converse_stream(
        self,
        prompt: str,
        *,
        system: str | None = None,
        guardrail_id: str | None = None,
        max_tokens: int = 4096,
        guard_content: str | None = None,
        model_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Buffered: the whole answer is screened before it is released, then yielded once."""
        result = await self.converse(
            prompt,
            system=system,
            guardrail_id=guardrail_id,
            max_tokens=max_tokens,
            guard_content=guard_content,
            model_id=model_id,
        )
        if result.guardrail_blocked:
            raise GuardrailBlockedError(f"guardrail_{result.outcome.value}")
        yield result.text

    async def health_check(self) -> dict[str, Any]:
        """The Bedrock embedding probe, plus whether the Portkey key is readable (no billable call)."""
        status = await super().health_check()
        try:
            if not self._api_key:
                await self._load_secret()
        except Exception:
            return {"status": "error", "detail": "Portkey credentials unavailable"}
        return {**status, "gateway": "portkey"}

    async def close(self) -> None:
        """Release the HTTP pool, the guardrail client and the Bedrock base."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None
        if self._guardrail_client is not None:
            self._guardrail_client.close()
            self._guardrail_client = None
        await super().close()
