"""Gemini Developer API adapter, with bounded extraction and optional read-only history lookup."""

import asyncio
import re
from collections.abc import Callable

import httpx

from .contracts import (
    JSON,
    load_json,
    load_provider_json,
    parse_provider_envelope,
    safe_integer,
)
from .errors import SemanticError
from .gateway import resolve_gateway
from .history_tool import TOOL_SCHEMA, HistoryTool, bounded_tool_loop
from .prompt import PROVIDER_SCHEMA, system_prompt
from .provider_stream import AnalysisCallback, AnalysisDecoder, iter_sse_data
from .scheduled_tool import ScheduledExpenseTool
from .tracing import observe

DEFAULT_MODEL = "gemini-3.5-flash-lite"
MODEL = re.compile(
    r"gemini-(?:2\.5-flash(?:-lite)?|3\.5-flash-lite|3\.6-flash|3\.8-flash)"
)
BLOCKED = {
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
}
_ALLOWLISTED_UPSTREAM_FIELDS = frozenset(
    {
        "generation_config.response_format.text.mime_type",
        "generation_config.response_format.text.schema",
        "generation_config.thinking_config.thinking_level",
        "generation_config.max_output_tokens",
    }
)
_TOOL_UPSTREAM_FIELD = re.compile(
    r"tools\[\d+\]\.function_declarations\[\d+\](?:\.[a-z0-9_.\[\]]+)?"
)
_UPSTREAM_FIELD_MESSAGE = re.compile(
    r'(?:Invalid value|Unknown name "[^"]*") at \'([^\']+)\''
)
_INVALID_JSON_PAYLOAD_FIELD = re.compile(
    r"Invalid JSON payload received\b[^']*?\bat '([^']+)'"
)
_MAX_UPSTREAM_FIELD_LEN = 200


class Provider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        model: str = DEFAULT_MODEL,
        deadline: float = 15,
        *,
        gateway_url: str = "",
        gateway_token: str = "",
    ):
        self.client = client
        self.api_key = api_key
        self.model = model
        self.deadline = deadline
        self.gateway_url = gateway_url
        self.gateway_token = gateway_token

    def request_body(self, text: str, context: JSON) -> JSON:
        if not self.api_key or not MODEL.fullmatch(self.model):
            raise SemanticError(502, "provider_configuration")
        thinking = (
            {"thinkingBudget": 0}
            if self.model.startswith("gemini-2.5-")
            else {
                "thinkingLevel": "LOW"
                if self.model == "gemini-3.8-flash"
                else "MINIMAL"
            }
        )
        return {
            "systemInstruction": {"parts": [{"text": system_prompt(context)}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "candidateCount": 1,
                "maxOutputTokens": 800,
                "thinkingConfig": thinking,
                "responseFormat": {
                    "text": {"mimeType": "APPLICATION_JSON", "schema": PROVIDER_SCHEMA}
                },
            },
        }

    @staticmethod
    async def http_error(response: httpx.Response) -> SemanticError:
        diagnostics: JSON = {"upstreamHttpStatus": response.status_code}
        # Provider errors may echo private input. Retain only allowlisted metadata.
        body = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 8192:
                    break
                body.extend(chunk)
            else:
                try:
                    data = load_json(bytes(body))
                    error = data.get("error", {}) if isinstance(data, dict) else {}
                    if isinstance(error, dict):
                        if error.get("status") in (
                            "INVALID_ARGUMENT",
                            "UNAUTHENTICATED",
                            "PERMISSION_DENIED",
                            "NOT_FOUND",
                            "RESOURCE_EXHAUSTED",
                            "INTERNAL",
                            "UNAVAILABLE",
                            "FAILED_PRECONDITION",
                            "DEADLINE_EXCEEDED",
                        ):
                            diagnostics["upstreamCode"] = error["status"]
                        message = error.get("message")
                        if isinstance(message, str):
                            match = _UPSTREAM_FIELD_MESSAGE.search(
                                message
                            ) or _INVALID_JSON_PAYLOAD_FIELD.search(message)
                            if match:
                                field = match[1]
                                if field in _ALLOWLISTED_UPSTREAM_FIELDS or (
                                    len(field) <= _MAX_UPSTREAM_FIELD_LEN
                                    and _TOOL_UPSTREAM_FIELD.fullmatch(field)
                                ):
                                    diagnostics["upstreamField"] = field
                except (ValueError, TypeError, UnicodeError):
                    pass
        except httpx.HTTPError as error:
            diagnostics["exceptionType"] = type(error).__name__
        return SemanticError(502, "provider_error", diagnostics=diagnostics)

    def result(self, envelope: JSON, usage: JSON, entry: str) -> JSON:
        output = usage.get("candidatesTokenCount")
        thoughts = usage.get("thoughtsTokenCount", 0)
        result: JSON = {
            "raw": envelope["extraction"],
            **{k: envelope[k] for k in ("intent", "reply") if k in envelope},
            "analysis": envelope["analysis"],
            "model": self.model,
            "inputTokens": usage.get("promptTokenCount")
            if safe_integer(usage.get("promptTokenCount"))
            else None,
            "outputTokens": output + thoughts
            if safe_integer(output)
            and safe_integer(thoughts)
            and safe_integer(output + thoughts)
            else None,
        }

        if envelope.get("extractionSchemaInvalid"):
            result.update(
                extractionSchemaInvalid=True,
                providerEntry=entry,
                upstreamVia="ai_gateway" if self.gateway_url else "direct",
            )
        return result

    @staticmethod
    def candidate(data: JSON) -> JSON | None:
        if data.get("promptFeedback", {}).get("blockReason"):
            raise SemanticError(502, "provider_refusal")
        candidates = data.get("candidates")
        if candidates is None or candidates == []:
            if "usageMetadata" in data:
                return None
            raise ValueError("Missing candidates")
        if (
            not isinstance(candidates, list)
            or len(candidates) != 1
            or not isinstance(candidates[0], dict)
        ):
            raise ValueError("Invalid candidates")
        candidate = candidates[0]
        if candidate.get("finishReason") in BLOCKED:
            raise SemanticError(502, "provider_refusal")
        if candidate.get("finishReason") == "MAX_TOKENS":
            raise SemanticError(
                502,
                "provider_invalid",
                diagnostics={
                    "validationStage": "candidate",
                    "finishReason": "MAX_TOKENS",
                },
            )
        if candidate.get("finishReason") not in (None, "STOP"):
            raise ValueError("Incomplete output")
        return candidate

    @staticmethod
    def text(candidate: JSON) -> str:
        parts = candidate.get("content", {}).get("parts", [])
        if not isinstance(parts, list):
            raise ValueError("Invalid parts")
        texts = []
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError("Invalid part")
            if part.get("thought") is True:
                continue
            if not isinstance(part.get("text"), str) or not set(part) <= {
                "text",
                "thought",
                "thoughtSignature",
            }:
                raise ValueError("Invalid output part")
            texts.append(part["text"])
        return "".join(texts)

    async def __call__(self, text: str, context: JSON) -> JSON:
        base, headers = resolve_gateway(
            self.gateway_url, self.gateway_token, self.api_key, "text"
        )
        via = "ai_gateway" if self.gateway_url else "direct"
        body = self.request_body(text, context)
        stage = "response"
        try:
            async with asyncio.timeout(self.deadline):
                with observe("gemini-text", model=self.model) as generation:
                    response = await self.client.post(
                        f"{base}/v1beta/models/{self.model}:generateContent",
                        headers=headers,
                        json=body,
                    )
                    if not response.is_success:
                        raise await self.http_error(response)
                    data = load_json(response.content)
                    generation.tokens(
                        data.get("usageMetadata") if isinstance(data, dict) else None
                    )
                stage = "candidate"
                candidate = self.candidate(data)
                if not candidate or candidate.get("finishReason") != "STOP":
                    raise ValueError("Incomplete output")
                stage = "content"
                output = self.text(candidate)
                stage = "json"
                raw = load_provider_json(output)
                stage = "envelope"
                envelope = parse_provider_envelope(raw)
                stage = "usage"
                return self.result(envelope, data.get("usageMetadata") or {}, "call")
        except SemanticError as error:
            error.diagnostics["upstreamVia"] = via
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise SemanticError(
                504, "provider_timeout", diagnostics={"upstreamVia": via}
            ) from None
        except httpx.HTTPError as e:
            raise SemanticError(
                502,
                "provider_error",
                diagnostics={"exceptionType": type(e).__name__, "upstreamVia": via},
            ) from None
        except (ValueError, TypeError, AttributeError, KeyError, UnicodeError) as error:
            raise SemanticError(
                502,
                "provider_invalid",
                diagnostics={
                    "upstreamVia": via,
                    "validationStage": stage,
                    "exceptionType": type(error).__name__,
                },
            ) from None

    async def with_tool(
        self,
        text: str,
        context: JSON,
        tool: HistoryTool | None = None,
        *,
        scheduled_tool: ScheduledExpenseTool | None = None,
        on_model_call: Callable[[], None] | None = None,
    ) -> JSON:
        base, headers = resolve_gateway(
            self.gateway_url, self.gateway_token, self.api_key, "text-tool"
        )
        via = "ai_gateway" if self.gateway_url else "direct"
        usage: JSON = {}
        model_calls = 0

        final_call = False

        async def call(
            final: bool,
            exchange: list[JSON],
            declarations: list[JSON] | None = None,
        ) -> JSON:
            nonlocal final_call, model_calls
            if on_model_call is not None:
                on_model_call()
            final_call = final
            model_calls += 1
            body = self.request_body(text, context)
            if not final:
                body["generationConfig"].pop("responseFormat")
                decls = declarations if declarations is not None else [TOOL_SCHEMA]
                body["tools"] = [{"functionDeclarations": decls}]
            body["contents"].extend(exchange)
            with observe(
                "gemini-final" if final else "gemini-text", model=self.model
            ) as generation:
                response = await self.client.post(
                    f"{base}/v1beta/models/{self.model}:generateContent",
                    headers=headers,
                    json=body,
                )
                if not response.is_success:
                    raise await self.http_error(response)
                data = load_json(response.content)
                generation.tokens(
                    data.get("usageMetadata") if isinstance(data, dict) else None
                )
            for key in (
                "promptTokenCount",
                "candidatesTokenCount",
                "thoughtsTokenCount",
            ):
                value = (data.get("usageMetadata") or {}).get(
                    key, 0 if key == "thoughtsTokenCount" else None
                )
                usage[key] = (
                    usage.get(key, 0) + value
                    if safe_integer(value) and usage.get(key, 0) is not None
                    else None
                )
            candidate = self.candidate(data)
            if not candidate or candidate.get("finishReason") != "STOP":
                raise ValueError("Incomplete output")
            return candidate

        def parse(candidate: JSON) -> JSON:
            envelope = parse_provider_envelope(load_provider_json(self.text(candidate)))
            if not final_call and envelope.get("extractionSchemaInvalid"):
                # Preserve the tool loop's schema-only final call.
                raise ValueError("Invalid extraction")
            return envelope

        def usage_meta() -> JSON:
            output = usage.get("candidatesTokenCount")
            thoughts = usage.get("thoughtsTokenCount", 0)
            return {
                "model": self.model,
                "inputTokens": usage.get("promptTokenCount")
                if safe_integer(usage.get("promptTokenCount"))
                else None,
                "outputTokens": output + thoughts
                if safe_integer(output)
                and safe_integer(thoughts)
                and safe_integer(output + thoughts)
                else None,
            }

        try:
            async with asyncio.timeout(self.deadline):
                envelope = await bounded_tool_loop(
                    call, parse, tool, scheduled_tool=scheduled_tool
                )
                if envelope is None:
                    if scheduled_tool is not None and scheduled_tool.written:
                        return {
                            "raw": None,
                            "modelCalls": model_calls,
                            **usage_meta(),
                        }
                    if scheduled_tool is not None and scheduled_tool.calls > 0:
                        return {
                            "raw": None,
                            "modelCalls": model_calls,
                            **usage_meta(),
                        }
                    return {
                        "raw": {},
                        "model": self.model,
                        "historyBlocked": True,
                        "modelCalls": model_calls,
                    }
                return {
                    **self.result(envelope, usage, "with_tool"),
                    "modelCalls": model_calls,
                }
        except SemanticError as error:
            if scheduled_tool is not None and scheduled_tool.written:
                return {"raw": None, **usage_meta()}
            error.diagnostics["upstreamVia"] = via
            raise
        except (TimeoutError, httpx.TimeoutException):
            if scheduled_tool is not None and scheduled_tool.written:
                return {"raw": None, **usage_meta()}
            raise SemanticError(
                504, "provider_timeout", diagnostics={"upstreamVia": via}
            ) from None
        except httpx.HTTPError:
            if scheduled_tool is not None and scheduled_tool.written:
                return {"raw": None, **usage_meta()}
            raise SemanticError(
                502, "provider_error", diagnostics={"upstreamVia": via}
            ) from None
        except (ValueError, TypeError, AttributeError, KeyError, UnicodeError):
            if scheduled_tool is not None and scheduled_tool.written:
                return {"raw": None, **usage_meta()}
            if scheduled_tool is not None and scheduled_tool.calls > 0:
                return {"raw": None, **usage_meta()}
            raise SemanticError(
                502, "provider_invalid", diagnostics={"upstreamVia": via}
            ) from None

    async def stream(
        self, text: str, context: JSON, on_analysis: AnalysisCallback
    ) -> JSON:
        base, headers = resolve_gateway(
            self.gateway_url, self.gateway_token, self.api_key, "text-stream"
        )
        via = "ai_gateway" if self.gateway_url else "direct"
        body = self.request_body(text, context)
        decoder = AnalysisDecoder()
        usage: JSON = {}
        finished = False
        stage = "sse"
        try:
            async with asyncio.timeout(self.deadline):
                with observe("gemini-stream", model=self.model) as generation:
                    async with self.client.stream(
                        "POST",
                        f"{base}/v1beta/models/{self.model}:streamGenerateContent",
                        params={"alt": "sse"},
                        headers=headers,
                        json=body,
                    ) as response:
                        if not response.is_success:
                            raise await self.http_error(response)
                        async for payload in iter_sse_data(response.aiter_bytes()):
                            stage = "response"
                            data = load_provider_json(payload)
                            stage = "candidate"
                            candidate = self.candidate(data)
                            if "usageMetadata" in data:
                                usage = data["usageMetadata"] or {}
                                generation.tokens(usage)
                            if candidate is None:
                                stage = "sse"
                                continue
                            if finished:
                                raise ValueError("Candidate after completion")
                            stage = "content"
                            output = self.text(candidate)
                            stage = "analysis"
                            delta = decoder.feed(output)
                            if delta:
                                await on_analysis(delta)
                            finished = candidate.get("finishReason") == "STOP"
                            stage = "sse"
                stage = "completion"
                if not finished:
                    raise ValueError("Missing completion")
                stage = "json"
                raw = load_provider_json(decoder.buffer)
                stage = "analysis"
                envelope = parse_provider_envelope(raw)
                decoder.finish(envelope["analysis"])
                stage = "usage"
                return self.result(envelope, usage, "stream")
        except SemanticError as error:
            error.diagnostics["upstreamVia"] = via
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise SemanticError(
                504, "provider_timeout", diagnostics={"upstreamVia": via}
            ) from None
        except httpx.HTTPError as e:
            raise SemanticError(
                502,
                "provider_error",
                diagnostics={"exceptionType": type(e).__name__, "upstreamVia": via},
            ) from None
        except (ValueError, TypeError, AttributeError, KeyError, UnicodeError) as error:
            raise SemanticError(
                502,
                "provider_invalid",
                diagnostics={
                    "upstreamVia": via,
                    "validationStage": stage,
                    "exceptionType": type(error).__name__,
                },
            ) from None
