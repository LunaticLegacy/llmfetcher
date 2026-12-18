from __future__ import annotations
from typing_extensions import override

from ..multimodal import image_blocks, bounded_resolver

import json
import inspect
from typing import Iterable, Mapping, Optional, Sequence

from ..context_handlers.placement import RESUME_PROMPT
from ..llm_types import LLMOutput, LLMToolCall, TokenUsage
from ._tool_schemas import to_anthropic_tool_schemas
from .base import _UsageLike, JSONValue, LLMBackendConfig, LLMBackendHandler, ToolDefinition, ToolSchemaDict


class AnthropicHandler(LLMBackendHandler):
    provider_names = frozenset({"anthropic"})

    def __init__(self, fetcher, backend: LLMBackendConfig) -> None:
        super().__init__(fetcher, backend)
        import anthropic

        client_kwargs = {
            "api_key": backend.api_key,
            "timeout": backend.timeout,
        }
        if backend.api_url:
            client_kwargs["base_url"] = backend.api_url
        self.client = anthropic.Anthropic(**client_kwargs)

    def convert_messages(self, messages: list[dict[str, str]]) -> tuple[list[dict[str, JSONValue]], Optional[str]]:
        anthropic_messages: list[dict[str, JSONValue]] = []
        system_parts: list[str] = []
        pending_tool_results: list[dict[str, JSONValue]] = []
        resolver = bounded_resolver(getattr(self.fetcher, 'image_resolver', None))

        def flush_tool_results() -> None:
            if pending_tool_results:
                anthropic_messages.append({"role": "user", "content": pending_tool_results.copy()})
                pending_tool_results.clear()

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            images = image_blocks(msg.get('images', []), resolver, 'anthropic')
            if images:
                if role not in {'user', 'tool'}:
                    raise ValueError('Images require user or tool messages')
                content = ([{'type': 'text', 'text': content}] if content else []) + images
            if role == "system":
                flush_tool_results()
                if content:
                    system_parts.append(content)
                continue
            if role == "tool":
                tool_call_id = msg.get("tool_call_id", "")
                pending_tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_call_id,
                        "content": content,
                    }
                )
            elif role == 'assistant' and msg.get('tool_calls'):
                flush_tool_results()
                blocks = [{'type': 'text', 'text': content}] if content else []
                blocks.extend({'type': 'tool_use', 'id': call['id'],
                               'name': call['name'], 'input': call.get('arguments', {})}
                              for call in msg['tool_calls'])
                anthropic_messages.append({'role': 'assistant', 'content': blocks})
            else:
                flush_tool_results()
                anthropic_messages.append({"role": role, "content": content})

        flush_tool_results()
        # Anthropic requires the first conversation turn to be a user message.
        # Compaction can retain an assistant-only tail after archiving the last
        # user turn, so anchor continuation requests with the same derived
        # user turn the linear handler uses.
        if anthropic_messages and anthropic_messages[0].get("role") != "user":
            anthropic_messages.insert(0, {"role": "user", "content": RESUME_PROMPT})
        system_message = "\n\n".join(system_parts) if system_parts else None
        return anthropic_messages, system_message

    def prepare_tools(
        self,
        tools: Optional[Sequence[ToolDefinition]],
    ) -> Optional[list[ToolSchemaDict]]:
        """Prepare tools for Anthropic's `input_schema` tool format."""
        return to_anthropic_tool_schemas(tools)

    @staticmethod
    def _wire_tool_name(name: str) -> str:
        if name and all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in name):
            return name
        encoded = []
        for ch in name:
            encoded.append(ch if ch.isascii() and (ch.isalnum() or ch in "_-") else f"__x{ord(ch):x}__")
        return "".join(encoded) or "tool"

    def prepare_tools_with_mapping(self, tools):
        schemas = to_anthropic_tool_schemas(tools)
        if not schemas:
            return schemas, {}, {}
        internal_to_wire: dict[str, str] = {}
        wire_to_internal: dict[str, str] = {}
        normalized: list[ToolSchemaDict] = []
        for schema in schemas:
            if not isinstance(schema, dict) or not isinstance(schema.get("name"), str):
                normalized.append(schema)
                continue
            internal = schema["name"]
            wire = self._wire_tool_name(internal)
            if wire in wire_to_internal and wire_to_internal[wire] != internal:
                raise ValueError(f"Anthropic tool name collision: {internal} and {wire_to_internal[wire]} -> {wire}")
            internal_to_wire[internal] = wire
            wire_to_internal[wire] = internal
            normalized.append({**schema, "name": wire})
        return normalized, internal_to_wire, wire_to_internal

    def _normalize_anthropic_blocks(
        self,
        blocks: Iterable[object | Mapping[str, JSONValue]],
    ) -> tuple[str, str, list[LLMToolCall]]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[LLMToolCall] = []

        for block in blocks:
            block_type = self._read_field(block, "type", None)
            if block_type == "text":
                text_parts.append(str(self._read_field(block, "text", "")))
            elif block_type in {"thinking", "reasoning"}:
                reasoning = self._read_field(block, "thinking", None)
                if reasoning is None:
                    reasoning = self._read_field(block, "text", "")
                reasoning_parts.append(str(reasoning))
            elif block_type == "tool_use":
                name = self._read_field(block, "name", "")
                if not name:
                    continue
                tool_calls.append(
                    LLMToolCall(
                        name=str(name),
                        arguments=self._parse_arguments(self._read_field(block, "input", {})),
                        call_id=self._read_field(block, "id", None),
                        source="anthropic",
                    )
                )

        return "".join(text_parts), "".join(reasoning_parts), tool_calls

    def create_completion(
        self,
        *,
        messages,
        temperature: float,
        max_tokens: int,
        stream: bool,
        tools=None,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
    ):
        anthropic_messages, system_prompt = self.convert_messages(messages)
        kwargs = {
            "model": self.backend.model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        # anthropic-python 1.x removed deprecated sampling parameters from
        # ``Messages.create``.  Native Anthropic endpoints should therefore
        # omit temperature when the installed SDK does not declare it, while
        # custom Anthropic-compatible endpoints (for example DeepSeek) still
        # need the field in the JSON body.  ``extra_body`` is the SDK's
        # supported escape hatch for those provider-specific fields.
        create = self.client.messages.create
        try:
            supports_temperature = "temperature" in inspect.signature(create).parameters
        except (TypeError, ValueError):
            # Test doubles and unusual SDK wrappers may not expose a
            # signature; preserve the historical direct-argument behavior.
            supports_temperature = True
        extra = dict(self.backend.extra)
        if not supports_temperature:
            kwargs.pop("temperature", None)
            if self.backend.api_url:
                body = extra.get("extra_body")
                if not isinstance(body, dict):
                    body = {}
                extra["extra_body"] = {**body, "temperature": temperature}
            # Never pass a deprecated top-level field from backend.extra to a
            # current SDK either; it would recreate the TypeError above.
            extra.pop("temperature", None)
        if system_prompt:
            kwargs["system"] = system_prompt
        if tools:
            kwargs["tools"] = tools
        kwargs.update(extra)
        return create(**kwargs)

    def normalize_completion_response(self, response) -> LLMOutput:
        blocks = self._read_field(response, "content", None) or []
        content, reasoning, tool_calls = self._normalize_anthropic_blocks(blocks)
        return LLMOutput(
            content=content,
            provider=self.backend.provider,
            backend_name=self.backend.name,
            model=self.backend.model,
            role=self._read_field(response, "role", "assistant") or "assistant",
            reasoning_content=reasoning,
            tool_calls=tool_calls,
            stop_reason=self._read_field(response, "stop_reason", None),
            usage=self.normalize_usage(self._read_field(response, "usage", None)),
        )

    @override
    def normalize_usage(
        self,
        usage: _UsageLike | Mapping[str, JSONValue] | None,
    ) -> TokenUsage:
        """Include cache reads/writes in input; count only reads as cache hits.

        Anthropic Messages reports uncached input separately from cached input.
        DeepSeek's Messages-compatible endpoint uses the same convention. The
        existing TokenUsage contract remains unchanged for downstream consumers.
        """
        raw = dict(usage) if isinstance(usage, Mapping) else self._usage_to_dict(usage)
        # Lightweight usage objects need not implement SDK model_dump; the
        # base extractor only copies their common input/output attributes.
        for name in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if name not in raw:
                value = getattr(usage, name, None)
                if value is not None:
                    raw[name] = value
        normalized = super().normalize_usage(raw)
        cache_read = int(raw.get("cache_read_input_tokens") or 0)
        cache_write = int(raw.get("cache_creation_input_tokens") or 0)
        normalized.input_tokens += cache_read + cache_write
        normalized.cached_tokens = cache_read
        normalized.total_tokens = normalized.input_tokens + normalized.output_tokens
        return normalized

    def iter_stream_text(
        self,
        response,
        *,
        output_reasoning: bool,
        usage_capture=None,
        wire_name_to_internal_name: Optional[dict[str, str]] = None,
    ) -> Iterable[str]:
        in_thinking = False
        streamed_tool_calls: dict[int, dict[str, object | None]] = {}

        def _read_tool_block_field(block: object | Mapping[str, JSONValue] | None, name: str, default: object | JSONValue | None = None):
            return self._read_field(block, name, default)

        def _merge_tool_call(
            index: int,
            *,
            call_id: object | JSONValue | None = None,
            name: object | JSONValue | None = None,
            input_payload: object | JSONValue | None = None,
        ) -> None:
            entry = streamed_tool_calls.setdefault(
                index,
                {
                    "name": "",
                    "call_id": None,
                    "input_dict": None,
                    "input_fragments": [],
                },
            )
            if name:
                entry["name"] = str(name).strip()
            if call_id:
                entry["call_id"] = str(call_id).strip() or None

            if isinstance(input_payload, dict):
                existing_dict = entry.get("input_dict")
                merged = dict(existing_dict) if isinstance(existing_dict, dict) else {}
                merged.update(input_payload)
                entry["input_dict"] = merged
            elif isinstance(input_payload, str) and input_payload.strip():
                fragments = entry.setdefault("input_fragments", [])
                if isinstance(fragments, list):
                    fragments.append(input_payload)

        for chunk in response:
            if isinstance(chunk, dict):
                event_type = chunk.get("type")
                delta = chunk.get("delta")
            else:
                event_type = getattr(chunk, "type", None)
                delta = getattr(chunk, "delta", None)

            # Capture Anthropic streaming usage: message_start carries
            # input_tokens (on chunk.message.usage) and message_delta carries
            # output_tokens (on chunk.usage). Merging both reproduces the
            # same usage shape normalize_completion_response would receive.
            if usage_capture is not None:
                if event_type == "message_delta":
                    usage_capture.merge(self._read_field(chunk, "usage", None))
                elif event_type == "message_start":
                    message = self._read_field(chunk, "message", None)
                    usage_capture.merge(self._read_field(message, "usage", None))

            match event_type:

                case "content_block_start":
                    block = chunk.get("content_block") if isinstance(chunk, dict) else getattr(chunk, "content_block", None)
                    block_type = self._read_field(block, "type", None)
                    if block_type == "text":
                        content = self._read_field(block, "text", None)
                        if in_thinking and content:
                            yield "\n</think>\n"
                            in_thinking = False
                        if content:
                            yield str(content)
                    elif block_type in {"thinking", "reasoning"} and output_reasoning:
                        reasoning = self._extract_reasoning(block)
                        if reasoning:
                            if not in_thinking:
                                yield "\n<think>\n"
                                in_thinking = True
                            yield reasoning
                    elif block_type == "tool_use":
                        index = self._read_field(chunk, "index", len(streamed_tool_calls))
                        _merge_tool_call(
                            int(index),
                            call_id=self._read_field(block, "id", None),
                            name=self._read_field(block, "name", None),
                            input_payload=self._read_field(block, "input", None),
                        )
                    continue

                case "content_block_delta":
                    delta_type = self._read_field(delta, "type", None)
                    if delta_type == "text_delta":
                        text = self._read_field(delta, "text", None)
                        if in_thinking and text:
                            yield "\n</think>\n"
                            in_thinking = False
                        if text:
                            yield str(text)
                    elif delta_type in {"thinking_delta", "reasoning_delta"} and output_reasoning:
                        reasoning = self._extract_reasoning(delta)
                        if reasoning:
                            if not in_thinking:
                                yield "\n<think>\n"
                                in_thinking = True
                            yield reasoning
                    elif delta_type in {"input_json_delta", "tool_use_delta", "input_json"}:
                        index = self._read_field(chunk, "index", None)
                        if index is None:
                            index = len(streamed_tool_calls)
                        payload = self._read_field(delta, "partial_json", None)
                        if payload is None:
                            payload = self._read_field(delta, "input", None)
                        _merge_tool_call(int(index), input_payload=payload)
                    continue

                case "text_delta":
                    content = self._extract_content(delta or chunk)
                    if in_thinking and content:
                        yield "\n</think>\n"
                        in_thinking = False
                    if content:
                        yield content
                    continue

            if event_type in {"thinking_delta", "reasoning_delta"} and output_reasoning:
                reasoning = self._extract_reasoning(delta or chunk)
                if reasoning:
                    if not in_thinking:
                        yield "\n<think>\n"
                        in_thinking = True
                    yield reasoning

        if in_thinking:
            yield "\n</think>\n"

        if streamed_tool_calls:
            for index in sorted(streamed_tool_calls):
                entry = streamed_tool_calls[index]
                name = str(entry.get("name", "") or "").strip()
                if not name:
                    continue
                raw_arguments = entry.get("input_dict")
                fragments = entry.get("input_fragments", [])
                if isinstance(raw_arguments, dict):
                    parsed_fragments: dict[str, object] = {}
                    if isinstance(fragments, list) and fragments:
                        payload = "".join(str(fragment) for fragment in fragments).strip()
                        if payload:
                            try:
                                parsed = json.loads(payload)
                            except json.JSONDecodeError:
                                parsed = {}
                            if isinstance(parsed, dict):
                                parsed_fragments.update(parsed)
                    if parsed_fragments:
                        merged = dict(raw_arguments)
                        merged.update(parsed_fragments)
                        raw_arguments = merged
                elif isinstance(fragments, list) and fragments:
                    raw_arguments = "".join(str(fragment) for fragment in fragments).strip()
                arguments = raw_arguments
                if isinstance(raw_arguments, str):
                    try:
                        parsed = json.loads(raw_arguments)
                    except json.JSONDecodeError:
                        parsed = {}
                    arguments = parsed if isinstance(parsed, dict) else {}
                elif not isinstance(raw_arguments, dict):
                    arguments = {}
                payload = {
                    "name": (wire_name_to_internal_name or {}).get(name, name),
                    "arguments": arguments,
                }
                call_id = entry.get("call_id")
                if call_id:
                    payload["call_id"] = call_id
                yield "\n<tool_call>\n"
                yield json.dumps(payload, ensure_ascii=False)
                yield "\n</tool_call>\n"
