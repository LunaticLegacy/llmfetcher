"""Tool-name registry and per-handler boundary regression tests.

The registry replaces the old request-local ``wire -> internal`` mapping table.
These tests pin the properties that table could not offer:

* ``encode_tool_name`` / ``decode_tool_name`` round trip without consulting a
  request, for dotted MCP names as well as for names that need escaping;
* ``ToolNameRegistry`` owns the canonical <-> wire index, rejects an
  over-long name when the tool is registered, and renders the display layer;
* a name the model rewrote with mixed separators still resolves, and the
  legacy hybrid an old session stored is repaired instead of rejected;
* every provider boundary encodes outbound names and decodes inbound names
  exactly once (never twice, because decoding is not idempotent).
"""

from __future__ import annotations

import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from llmfetcher.fetcher_handlers.anthropic import AnthropicHandler
from llmfetcher.fetcher_handlers.codex import CodexHandler
from llmfetcher.fetcher_handlers.onnxruntime import (
    OnnxRuntimeGenAIHandler,
    _parse_xml_tool_calls,
)
from llmfetcher.fetcher_handlers.openai import OpenAIHandler
from llmfetcher.fetcher_handlers.openvino import OpenVINOHandler
from llmfetcher.llm_types import LLMBackendConfig, LLMToolCall, Tool, ToolSchema
from llmfetcher.tool_handler import ToolCallValidationError, ToolHandler
from llmfetcher.tool_name_registry import (
    MAX_WIRE_NAME_LENGTH,
    ToolNameRegistry,
    decode_tool_name,
    display_tool_name,
    encode_history_tool_name,
    encode_history_tool_names,
    encode_tool_name,
    encode_tool_schemas,
)

#: Strictest provider alphabet; no dots, so a dotted name cannot pass through.
WIRE_ALPHABET = re.compile(r"^[A-Za-z0-9_-]+$")

MCP_NAME = "mcp.wechat-devtools.simulator_screenshot"
MCP_WIRE = "mcp__wechat-devtools__simulator_screenshot"


class ToolNameCodecTests(unittest.TestCase):
    def test_dotted_mcp_names_use_plain_encoding(self) -> None:
        self.assertEqual(MCP_WIRE, encode_tool_name(MCP_NAME))
        self.assertRegex(MCP_WIRE, WIRE_ALPHABET)
        self.assertEqual(MCP_NAME, decode_tool_name(MCP_WIRE))

    def test_plain_names_pass_through_untouched(self) -> None:
        for name in ("read", "file_read", "read_task-plan_1"):
            self.assertEqual(name, encode_tool_name(name))
            self.assertEqual(name, decode_tool_name(name))

    def test_names_outside_the_plain_form_are_escaped(self) -> None:
        # ``__`` is the separator marker, ``._`` / ``_.`` would make the dot
        # replacement ambiguous, and non-ASCII is outside the wire alphabet.
        for name in ("a__b", "a._b", "a_.b", "mcp.wechat devtools.shot", "工具.读取"):
            wire = encode_tool_name(name)
            self.assertTrue(wire.startswith("___"), wire)
            self.assertRegex(wire, WIRE_ALPHABET)
            self.assertEqual(name, decode_tool_name(wire))

    def test_encoding_is_injective(self) -> None:
        names = [
            MCP_NAME,
            "a.b",
            "a__b",
            "a._b",
            "a_.b",
            "a-b",
            "a_b",
            "___a",
            "",
        ]
        wires = [encode_tool_name(name) for name in names]
        self.assertEqual(len(set(wires)), len(names))

    def test_model_rewritten_mixed_separators_still_decode(self) -> None:
        # The failure this codec exists for: the model saw both spellings and
        # answered with a hybrid that matched no key in the old mapping table.
        self.assertEqual(
            MCP_NAME,
            decode_tool_name("mcp__wechat-devtools.simulator_screenshot"),
        )
        self.assertEqual(MCP_NAME, decode_tool_name("mcp.wechat-devtools__simulator_screenshot"))

    def test_names_the_codec_never_produced_pass_through(self) -> None:
        for wire in (
            "",
            "totally_unknown_tool",
            "mcp.wechat-devtools.not_a_real_tool",
            # A hand-forged escape: valid UTF-8 hex, but not this codec's
            # output for that name (which stays plain).
            "___" + "abc".encode().hex(),
            # Longer than any encodable wire name, so never produced by us.
            "x" * (MAX_WIRE_NAME_LENGTH + 16),
        ):
            self.assertEqual(wire, decode_tool_name(wire))

    def test_decoding_is_not_idempotent(self) -> None:
        # Documents why exactly one decode per wire value is required.
        wire = encode_tool_name("a__b")
        self.assertEqual("a__b", decode_tool_name(wire))
        self.assertEqual("a.b", decode_tool_name(decode_tool_name(wire)))

    def test_over_long_wire_names_are_rejected_not_truncated(self) -> None:
        with self.assertRaises(ValueError):
            encode_tool_name("x" * (MAX_WIRE_NAME_LENGTH + 1))
        # Escaping grows the name: 33 characters become 3 + 2 * 33 = 69.
        with self.assertRaises(ValueError):
            encode_tool_name("a__" + "b" * 30)

    def test_wire_name_at_the_length_limit_is_accepted(self) -> None:
        name = "a." + "b" * (MAX_WIRE_NAME_LENGTH - 3)
        wire = encode_tool_name(name)
        self.assertEqual(MAX_WIRE_NAME_LENGTH, len(wire))
        self.assertEqual(name, decode_tool_name(wire))

    def test_encode_tool_schemas_rewrites_the_openai_function_shape(self) -> None:
        schema = {
            "type": "function",
            "function": {"name": MCP_NAME, "description": "shot", "parameters": {"type": "object"}},
        }
        encoded = encode_tool_schemas([schema], nested=True)

        self.assertEqual(MCP_WIRE, encoded[0]["function"]["name"])
        self.assertEqual("shot", encoded[0]["function"]["description"])
        self.assertEqual({"type": "object"}, encoded[0]["function"]["parameters"])
        # The input schema is not mutated in place.
        self.assertEqual(MCP_NAME, schema["function"]["name"])

    def test_encode_tool_schemas_rewrites_the_flat_shape(self) -> None:
        schema = {"name": MCP_NAME, "description": "shot", "input_schema": {"type": "object"}}
        encoded = encode_tool_schemas([schema])

        self.assertEqual(MCP_WIRE, encoded[0]["name"])
        self.assertEqual({"type": "object"}, encoded[0]["input_schema"])
        self.assertEqual(MCP_NAME, schema["name"])

    def test_encode_tool_schemas_ignores_empty_and_shapeless_input(self) -> None:
        self.assertIsNone(encode_tool_schemas(None))
        self.assertEqual([], encode_tool_schemas([]))
        odd = [{"type": "x"}, "raw", {"function": {"name": 5}}]
        self.assertEqual(odd, encode_tool_schemas(odd, nested=True))

    def test_encode_history_tool_names_rewrites_assistant_calls(self) -> None:
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "name": MCP_NAME, "arguments": {}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "done"},
            {"role": "assistant", "content": "plain", "tool_calls": "not-a-list"},
        ]
        encoded = encode_history_tool_names(messages)

        self.assertEqual(MCP_WIRE, encoded[1]["tool_calls"][0]["name"])
        self.assertEqual("c1", encoded[1]["tool_calls"][0]["id"])
        self.assertEqual(messages[0], encoded[0])
        self.assertEqual(messages[2], encoded[2])
        self.assertEqual(messages[3], encoded[3])
        # The provider-neutral history keeps its internal spelling.
        self.assertEqual(MCP_NAME, messages[1]["tool_calls"][0]["name"])


class HandlerBoundaryTests(unittest.TestCase):
    """Every provider boundary encodes outbound and decodes inbound once."""

    def backend(self, provider: str) -> LLMBackendConfig:
        return LLMBackendConfig("fake", provider, "model")

    def tool(self) -> Tool:
        return Tool(MCP_NAME, "shot", ToolSchema(), lambda: None)

    def test_openai_prepare_tools_emits_wire_names(self) -> None:
        handler = object.__new__(OpenAIHandler)
        schemas = handler.prepare_tools([self.tool()])

        self.assertEqual(MCP_WIRE, schemas[0]["function"]["name"])
        self.assertEqual(MCP_NAME, decode_tool_name(schemas[0]["function"]["name"]))

    def test_anthropic_prepare_tools_and_history_share_one_spelling(self) -> None:
        handler = object.__new__(AnthropicHandler)
        handler.fetcher = SimpleNamespace(image_resolver=None)

        schemas = handler.prepare_tools([self.tool()])
        self.assertEqual(MCP_WIRE, schemas[0]["name"])

        messages, _ = handler.convert_messages([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": MCP_NAME, "arguments": {}},
            ]},
        ])
        tool_use = messages[1]["content"][0]
        self.assertEqual("tool_use", tool_use["type"])
        self.assertEqual(schemas[0]["name"], tool_use["name"])

    def test_anthropic_normalization_decodes_tool_use_names(self) -> None:
        handler = object.__new__(AnthropicHandler)
        _, _, calls = handler._normalize_anthropic_blocks([
            {"type": "tool_use", "id": "c1", "name": MCP_WIRE, "input": {}},
        ])
        self.assertEqual([MCP_NAME], [call.name for call in calls])

    def test_codex_prepare_tools_and_history_share_one_spelling(self) -> None:
        handler = object.__new__(CodexHandler)
        handler.backend = self.backend("codex")

        schemas = handler.prepare_tools([self.tool()])
        self.assertEqual(MCP_WIRE, schemas[0]["name"])

        _, items = CodexHandler._input_items([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": MCP_NAME, "arguments": {}},
            ]},
        ])
        function_call = items[1]
        self.assertEqual("function_call", function_call["type"])
        self.assertEqual(schemas[0]["name"], function_call["name"])

    def test_codex_normalization_decodes_function_call_names(self) -> None:
        handler = object.__new__(CodexHandler)
        handler.backend = self.backend("codex")
        output = handler.normalize_completion_response(SimpleNamespace(
            output_text="",
            output=[{"type": "function_call", "name": MCP_WIRE, "arguments": "{}", "call_id": "c1"}],
            status="completed",
            usage=None,
        ))
        self.assertEqual([MCP_NAME], [call.name for call in output.tool_calls])

    def test_onnxruntime_prepare_tools_and_history_share_one_spelling(self) -> None:
        handler = object.__new__(OnnxRuntimeGenAIHandler)

        schemas = handler.prepare_tools([self.tool()])
        self.assertEqual(MCP_WIRE, schemas[0]["function"]["name"])

        history = handler.build_chat_history([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": MCP_NAME, "arguments": {}},
            ]},
        ])
        self.assertEqual(schemas[0]["function"]["name"], history[0]["tool_calls"][0]["name"])

    def test_onnxruntime_xml_parser_decodes_emitted_names(self) -> None:
        parsed = _parse_xml_tool_calls(
            '<tool_call>{"name": "%s", "arguments": {"x": 1}}</tool_call>' % MCP_WIRE
        )
        self.assertEqual([MCP_NAME], [call.tool_name for call in parsed])
        self.assertEqual({"x": 1}, parsed[0].arguments)

    def test_openvino_prepare_tools_emits_wire_names(self) -> None:
        handler = object.__new__(OpenVINOHandler)
        schemas = handler.prepare_tools([self.tool()])
        self.assertEqual(MCP_WIRE, schemas[0]["function"]["name"])

    def test_local_handlers_accept_the_shared_stream_signature(self) -> None:
        # Both local backends used to omit ``usage_capture``, which made the
        # fetcher's streamed call raise TypeError before any chunk was read.
        for cls in (OnnxRuntimeGenAIHandler, OpenVINOHandler):
            handler = object.__new__(cls)
            chunks = list(handler.iter_stream_text(
                ["hello"], output_reasoning=False, usage_capture=None,
            ))
            self.assertEqual(["hello"], chunks)

    def test_stream_payloads_carry_the_wire_name_for_the_central_decode(self) -> None:
        handler = object.__new__(OpenAIHandler)
        stream = [{
            "choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "c1",
                "function": {"name": MCP_WIRE, "arguments": json.dumps({"x": 1})},
            }]}}],
        }]
        text = "".join(handler.iter_stream_text(stream, output_reasoning=False))
        payload = json.loads(
            text.split("\n<tool_call>\n")[1].split("\n</tool_call>\n")[0]
        )

        # Handlers must not decode here: the streaming consumer owns the one
        # decode, and a second decode would corrupt escaped names.
        self.assertEqual(MCP_WIRE, payload["name"])
        self.assertEqual({"x": 1}, payload["arguments"])
        self.assertEqual(MCP_NAME, decode_tool_name(payload["name"]))

    def test_handlers_no_longer_accept_a_request_local_name_map(self) -> None:
        handler = object.__new__(OpenAIHandler)
        with self.assertRaises(TypeError):
            list(handler.iter_stream_text(
                [], output_reasoning=False, wire_name_to_internal_name={MCP_WIRE: MCP_NAME},
            ))
        self.assertFalse(hasattr(handler, "prepare_tools_with_mapping"))


class ToolNameRegistryTests(unittest.TestCase):
    """The registry owns the three name layers and the validation point."""

    def test_wire_safe_canonical_names_keep_their_spelling(self) -> None:
        registry = ToolNameRegistry()
        for name in ("read", "file_read", "read_task-plan_1"):
            self.assertEqual(name, registry.register(name))
            self.assertEqual(name, registry.wire(name))
            self.assertEqual(name, registry.canonical(name))
            self.assertEqual(name, registry.display(name))

    def test_mcp_names_expose_wire_and_display_layers(self) -> None:
        registry = ToolNameRegistry()

        self.assertEqual(MCP_WIRE, registry.register(MCP_NAME))
        self.assertEqual(MCP_WIRE, registry.wire(MCP_NAME))
        self.assertEqual(MCP_NAME, registry.canonical(MCP_WIRE))
        self.assertEqual(MCP_NAME, registry.canonical(MCP_NAME))
        self.assertEqual("wechat-devtools / simulator_screenshot", registry.display(MCP_NAME))
        self.assertEqual("wechat-devtools / simulator_screenshot", registry.display(MCP_WIRE))
        self.assertEqual("wechat-devtools / simulator_screenshot", display_tool_name(MCP_NAME))

    def test_display_name_leaves_unshaped_names_alone(self) -> None:
        self.assertEqual("file_read", display_tool_name("file_read"))
        self.assertEqual("mcp.onlytwo", display_tool_name("mcp.onlytwo"))

    def test_registration_rejects_an_over_long_name_up_front(self) -> None:
        registry = ToolNameRegistry()
        name = "x" * (MAX_WIRE_NAME_LENGTH + 1)

        with self.assertRaises(ValueError):
            registry.register(name)
        # A rejected name leaves no partial state behind.
        self.assertEqual(0, len(registry))
        self.assertNotIn(name, registry)

    def test_two_canonical_names_may_not_share_one_wire_name(self) -> None:
        registry = ToolNameRegistry()
        registry.register(MCP_NAME)

        with patch("llmfetcher.tool_name_registry.encode_tool_name", return_value=MCP_WIRE):
            with self.assertRaises(ValueError):
                registry.register("mcp.other.tool")
        # The first owner keeps the wire name.
        self.assertEqual(MCP_NAME, registry.canonical(MCP_WIRE))

    def test_unregister_frees_both_spellings(self) -> None:
        registry = ToolNameRegistry()
        registry.register(MCP_NAME)
        self.assertIn(MCP_NAME, registry)
        self.assertIn(MCP_WIRE, registry)

        self.assertTrue(registry.unregister(MCP_NAME))
        self.assertFalse(registry.unregister(MCP_NAME))
        self.assertNotIn(MCP_WIRE, registry)
        self.assertEqual(0, len(registry))

    def test_unknown_names_pass_through_for_the_unknown_tool_gate(self) -> None:
        registry = ToolNameRegistry()
        self.assertEqual("not_registered", registry.canonical("not_registered"))
        self.assertEqual("not_registered", registry.display("not_registered"))

    def test_legacy_hybrid_history_names_are_repaired_not_rejected(self) -> None:
        # Stored by sessions written while the request-local mapping was in
        # force: neither spelling, and escaping it would need 83 characters.
        hybrid = "mcp__wechat-devtools.simulator_screenshot"

        self.assertEqual(MCP_NAME, decode_tool_name(hybrid))
        self.assertEqual(MCP_WIRE, encode_history_tool_name(hybrid))
        # The schema path stays strict: a canonical name it cannot fit is a
        # registration error, never a silent reinterpretation.
        with self.assertRaises(ValueError):
            encode_tool_name(hybrid)
        self.assertTrue(encode_tool_name("a__b").startswith("___"))


class ToolHandlerRegistrationTests(unittest.TestCase):
    """A bad tool name fails while registering, not while a request runs."""

    def tool(self, name: str) -> Tool:
        return Tool(name, "shot", ToolSchema(), lambda: None)

    def test_tool_handler_rejects_an_over_long_name_at_registration(self) -> None:
        handler = ToolHandler()
        name = "x" * (MAX_WIRE_NAME_LENGTH + 1)

        with self.assertRaises(ValueError):
            handler.add_tool(self.tool(name))
        self.assertIsNone(handler.get(name))
        self.assertEqual(0, len(handler.tool_names))

    def test_tool_handler_keeps_canonical_and_wire_spellings(self) -> None:
        handler = ToolHandler()
        self.assertTrue(handler.add_tool(self.tool(MCP_NAME)))

        self.assertEqual(MCP_WIRE, handler.tool_names.wire(MCP_NAME))
        self.assertEqual(MCP_NAME, handler.tool_names.canonical(MCP_WIRE))
        self.assertEqual("wechat-devtools / simulator_screenshot", handler.tool_names.display(MCP_WIRE))

    def test_wire_name_in_a_tool_call_still_finds_the_tool(self) -> None:
        handler = ToolHandler()
        handler.add_tool(self.tool(MCP_NAME))

        handlers, arguments = handler.get_handlers_and_arguments([LLMToolCall(MCP_WIRE, {})])
        self.assertEqual(MCP_NAME, handler.tool_names.canonical(MCP_WIRE))
        self.assertIs(handler.tool_dict[MCP_NAME].handler, handlers[0])
        self.assertEqual({}, arguments[0])
        # An unregistered name still reaches the unknown-tool gate unchanged.
        rejected, _ = handler.get_handlers_and_arguments([LLMToolCall("not_registered", {})])
        with self.assertRaises(ToolCallValidationError) as caught:
            rejected[0]()
        self.assertIn("Unknown tool: not_registered", str(caught.exception))

    def test_removing_a_tool_frees_its_wire_name(self) -> None:
        handler = ToolHandler()
        handler.add_tool(self.tool(MCP_NAME))

        self.assertTrue(handler.remove_tool(MCP_NAME))
        self.assertEqual(0, len(handler.tool_names))
        self.assertTrue(handler.add_tool(self.tool(MCP_NAME)))


if __name__ == "__main__":
    unittest.main()
