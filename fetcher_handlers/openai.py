from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Optional, Sequence, List

from ..llm_types import LLMOutput, LLMToolCall, Tool
from ._tool_schemas import to_openai_tool_schemas
from .base import LLMBackendHandler, ToolDefinition, ToolSchemaDict
from ..multimodal import openai_image_messages, bounded_resolver


class OpenAIHandler(LLMBackendHandler):
    provider_names = frozenset({"openai"})
    default_base_url: str | None = None
    sdk_max_retries = 2

    def __init__(self, fetcher, backend):
        super().__init__(fetcher, backend)
        import openai
        self.client = openai.OpenAI(
            api_key=backend.api_key,
            base_url=backend.api_url or self.default_base_url,
            max_retries=self.sdk_max_retries,
        )

    @staticmethod
    def _normalize_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Convert backend-neutral ``tool_calls`` to OpenAI format.

        The context handler emits flat tool-call dicts
        (``{"id", "name", "arguments"}``).  OpenAI's API requires
        ``{"type": "function", "function": {"name": ..., "arguments": "..."}}``.
        """
        out: list[dict[str, Any]] = []
        for msg in messages:
            tc = msg.get("tool_calls")
            if tc and isinstance(tc, list):
                normalized: list[dict[str, Any]] = []
                for call in tc:
                    normalized.append({
                        "id": call.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": call.get("name", ""),
                            "arguments": json.dumps(
                                call.get("arguments", {}),
                                ensure_ascii=False,
                            ),
                        },
                    })
                msg = {**msg, "tool_calls": normalized}
            out.append(msg)
        return out

    def _requires_native_reasoning_content(self) -> bool:
        """Return whether this OpenAI-compatible endpoint requires replaying thinking.

        Kimi/Moonshot thinking endpoints use the OpenAI wire format but reject
        a follow-up request unless the prior assistant reasoning is sent back
        in ``reasoning_content``. Ordinary OpenAI-compatible endpoints do not
        accept that provider-specific field, so keep the behavior opt-in by
        connector profile, model, or endpoint URL.
        """
        profile = str(self.backend.compatibility_profile or "").strip().lower()
        model = str(self.backend.model or "").strip().lower()
        api_url = str(self.backend.api_url or "").strip().lower()
        return (
            profile in {"kimi", "moonshot"}
            or "kimi" in model
            or "moonshot" in model
            or "kimi" in api_url
            or "moonshot" in api_url
        )

    @staticmethod
    def _restore_native_reasoning(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Move rendered ``<think>`` blocks back to ``reasoning_content``."""
        pattern = re.compile(r"<think>(.*?)</think>", re.DOTALL)
        result: list[dict[str, Any]] = []
        for message in messages:
            if message.get("role") != "assistant" or not isinstance(message.get("content"), str):
                result.append(message)
                continue
            content = message["content"]
            matches = [match.strip() for match in pattern.findall(content) if match.strip()]
            if not matches:
                result.append(message)
                continue
            clean = pattern.sub("", content).strip()
            restored = {**message, "content": clean}
            if not restored.get("reasoning_content"):
                restored["reasoning_content"] = "\n\n".join(matches)
            result.append(restored)
        return result

    def prepare_tools(
        self,
        tools: Optional[Sequence[ToolDefinition]],
    ) -> Optional[list[ToolSchemaDict]]:
        """Prepare tools for OpenAI-compatible chat-completion APIs."""
        openai_schema: Optional[list[ToolSchemaDict]] = to_openai_tool_schemas(tools)
        return openai_schema

    @staticmethod
    def _wire_tool_name(name: str) -> str:
        if name and all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in name):
            return name
        encoded = []
        for ch in name:
            encoded.append(ch if ch.isascii() and (ch.isalnum() or ch in "_-") else f"__x{ord(ch):x}__")
        return "".join(encoded) or "tool"

    def prepare_tools_with_mapping(self, tools):
        schemas = to_openai_tool_schemas(tools)
        if not schemas:
            return schemas, {}, {}
        internal_to_wire: dict[str, str] = {}
        wire_to_internal: dict[str, str] = {}
        normalized: list[ToolSchemaDict] = []
        for schema in schemas:
            if not isinstance(schema, dict):
                normalized.append(schema)
                continue
            function = schema.get("function")
            if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                normalized.append(schema)
                continue
            internal = function["name"]
            wire = self._wire_tool_name(internal)
            if wire in wire_to_internal and wire_to_internal[wire] != internal:
                raise ValueError(f"OpenAI tool name collision: {internal} and {wire_to_internal[wire]} -> {wire}")
            internal_to_wire[internal] = wire
            wire_to_internal[wire] = internal
            normalized.append({**schema, "function": {**function, "name": wire}})
        return normalized, internal_to_wire, wire_to_internal

    def _normalize_openai_tool_calls(self, message: object | Mapping[str, Any] | None) -> list[LLMToolCall]:
        raw_calls = self._read_field(message, "tool_calls", None) or []
        calls: list[LLMToolCall] = []
        for raw_call in raw_calls:
            function = self._read_field(raw_call, "function", {}) or {}
            name = self._read_field(function, "name", "")
            if not name:
                continue
            calls.append(
                LLMToolCall(
                    name=str(name),
                    arguments=self._parse_arguments(self._read_field(function, "arguments", {})),
                    call_id=self._read_field(raw_call, "id", None),
                    source="openai_native",
                )
            )
        return calls

    def _message_reasoning(
        self,
        message: object | Mapping[str, Any] | None,
    ) -> str:
        """Extract reasoning text from a non-streamed assistant message.

        The generic OpenAI-compatible handler probes the common aliases
        (``reasoning_content``, then ``reasoning``) so it keeps working with
        compatible endpoints. Platform-specialised subclasses override this
        hook to read exactly their own field and never fall back to aliases
        owned by other providers (which caused thinking leakage).
        """
        reasoning = self._read_field(message, "reasoning_content", None)
        if reasoning is None:
            reasoning = self._read_field(message, "reasoning", None)
        return str(reasoning or "")

    def _delta_reasoning(
        self,
        delta: object | Mapping[str, Any] | None,
    ) -> Optional[str]:
        """Extract reasoning text from a single streamed delta.

        Same contract as :meth:`_message_reasoning` for streaming chunks.
        """
        if delta is None:
            return None
        if isinstance(delta, dict):
            reasoning = (
                delta.get("reasoning_content")
                or delta.get("reasoning")
                or delta.get("thinking")
            )
        else:
            reasoning = (
                getattr(delta, "reasoning_content", None)
                or getattr(delta, "reasoning", None)
                or getattr(delta, "thinking", None)
            )
        return str(reasoning) if reasoning else None

    def normalize_completion_response(self, response) -> LLMOutput:
        choices = self._read_field(response, "choices", None) or []
        choice = choices[0] if choices else None
        message = self._read_field(choice, "message", None) if choice is not None else None
        content = self._coerce_content_to_text(self._read_field(message, "content", None))
        reasoning = self._message_reasoning(message)

        return LLMOutput(
            content=content,
            provider=self.backend.provider,
            backend_name=self.backend.name,
            model=self.backend.model,
            role=self._read_field(message, "role", "assistant") or "assistant",
            reasoning_content=str(reasoning or ""),
            tool_calls=self._normalize_openai_tool_calls(message),
            stop_reason=self._read_field(choice, "finish_reason", None),
            usage=self.normalize_usage(self._read_field(response, "usage", None)),
        )

    def iter_stream_text(
        self,
        response,
        *,
        output_reasoning: bool,
        usage_capture=None,
        wire_name_to_internal_name: Optional[dict[str, str]] = None,
    ) -> Iterable[str]:
        in_thinking = False
        streamed_tool_calls: dict[int, dict[str, Any]] = {}

        def _read_tool_call_field(raw_call: object | Mapping[str, Any] | None, name: str, default: Any = None) -> Any:
            if isinstance(raw_call, dict):
                return raw_call.get(name, default)
            return getattr(raw_call, name, default)

        for chunk in response:
            # OpenAI-compatible streams carry usage on the final chunk (or
            # any chunk that reports it). Capture it before skipping chunks
            # that carry no choice delta so it is never discarded.
            if isinstance(chunk, dict):
                raw_usage = chunk.get("usage")
            else:
                raw_usage = getattr(chunk, "usage", None)
            if raw_usage is not None and usage_capture is not None:
                usage_capture.merge(self._usage_to_dict(raw_usage))
            if isinstance(chunk, dict):
                choices = chunk.get("choices")
            else:
                choices = getattr(chunk, "choices", None)
            if not choices:
                continue

            first_choice = choices[0]
            if isinstance(first_choice, dict):
                delta = first_choice.get("delta")
            else:
                delta = getattr(first_choice, "delta", None)
            if delta is None:
                continue

            reasoning = self._delta_reasoning(delta)
            if isinstance(delta, dict):
                content = delta.get("content") or delta.get("text")
                raw_tool_calls = delta.get("tool_calls") or []
            else:
                content = getattr(delta, "content", None) or getattr(delta, "text", None)
                raw_tool_calls = getattr(delta, "tool_calls", None) or []

            if reasoning and output_reasoning:
                if not in_thinking:
                    yield "\n<think>\n"
                    in_thinking = True
                yield str(reasoning)

            if content:
                if in_thinking:
                    yield "\n</think>\n"
                    in_thinking = False
                yield str(content)

            for raw_call in raw_tool_calls:
                index = _read_tool_call_field(raw_call, "index", None)
                if index is None:
                    index = len(streamed_tool_calls)
                function = _read_tool_call_field(raw_call, "function", {}) or {}
                name = _read_tool_call_field(function, "name", "")
                entry = streamed_tool_calls.setdefault(
                    int(index),
                    {
                        "name": "",
                        "call_id": None,
                        "arguments_fragments": [],
                        "arguments_dict": None,
                    },
                )
                if name:
                    entry["name"] = str(name)
                if not entry["name"]:
                    continue
                call_id = _read_tool_call_field(raw_call, "id", None)
                if call_id:
                    entry["call_id"] = call_id

                raw_arguments = _read_tool_call_field(function, "arguments", None)
                if isinstance(raw_arguments, dict):
                    entry["arguments_dict"] = raw_arguments
                elif raw_arguments is not None:
                    entry["arguments_fragments"].append(str(raw_arguments))

        if in_thinking:
            yield "\n</think>\n"

        if streamed_tool_calls:
            for index in sorted(streamed_tool_calls):
                entry = streamed_tool_calls[index]
                raw_arguments = entry["arguments_dict"]
                if raw_arguments is None:
                    raw_arguments = "".join(entry["arguments_fragments"]).strip()
                arguments = self._parse_arguments(raw_arguments)
                payload = {
                    "name": (wire_name_to_internal_name or {}).get(entry["name"], entry["name"]),
                    "arguments": arguments,
                }
                if entry["call_id"]:
                    payload["call_id"] = entry["call_id"]
                yield "\n<tool_call>\n"
                yield json.dumps(payload, ensure_ascii=False)
                yield "\n</tool_call>\n"
                
    def create_completion(
        self,
        *,
        messages,
        temperature: float,
        max_tokens: int,
        stream: bool,
        tools: List["Tool"] = None,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
    ):
        messages = openai_image_messages(
            messages, bounded_resolver(getattr(self.fetcher, 'image_resolver', None)))
        if self._requires_native_reasoning_content():
            messages = self._restore_native_reasoning(messages)
        messages = self._normalize_messages(messages)
        kwargs = {
            "model": self.backend.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": stream,
            "timeout": self.backend.timeout,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        # ``reasoning_effort`` is not part of the universally supported
        # OpenAI-compatible API.  A connector may opt in explicitly when its
        # endpoint documents support; auto remains wire-compatible everywhere.
        model_name = str(self.backend.model or "").lower()
        native_effort = bool(self.backend.extra.get("supports_reasoning_effort")) or model_name.startswith(("o1", "o3", "o4", "gpt-5"))
        if reasoning_effort != "auto" and native_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        # Ask the provider for a final usage chunk on the streaming wire so
        # the Agent can account for real per-call token consumption.
        if stream and "stream_options" not in kwargs and "stream_options" not in (self.backend.extra or {}):
            kwargs["stream_options"] = {"include_usage": True}
        kwargs.update(self.backend.extra)
        return self.client.chat.completions.create(**kwargs)
