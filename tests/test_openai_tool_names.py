"""OpenAI wire-name boundary regression tests."""

from __future__ import annotations

import json
import re
import unittest

from llmfetcher.fetcher_handlers.openai import OpenAIHandler
from llmfetcher.llm_types import Tool, ToolSchema
from llmfetcher.tool_name_registry import decode_tool_name, encode_tool_name

WIRE_ALPHABET = re.compile(r"^[A-Za-z0-9_-]+$")
MCP_NAME = "plugin.gzctf.gzctf_login"
MCP_WIRE = "plugin__gzctf__gzctf_login"


class OpenAIToolNameTests(unittest.TestCase):
    def test_invalid_names_are_normalized_and_reversible(self) -> None:
        handler = object.__new__(OpenAIHandler)
        tools = [Tool(MCP_NAME, "login", ToolSchema(), lambda: None)]

        schemas = handler.prepare_tools(tools)

        wire_name = schemas[0]["function"]["name"]
        self.assertNotEqual(wire_name, tools[0].name)
        self.assertRegex(wire_name, WIRE_ALPHABET)
        self.assertEqual(MCP_WIRE, wire_name)
        self.assertEqual(tools[0].name, decode_tool_name(wire_name))

    def test_valid_names_are_preserved(self) -> None:
        handler = object.__new__(OpenAIHandler)
        tools = [Tool("read_task-plan_1", "read", ToolSchema(), lambda: None)]

        schemas = handler.prepare_tools(tools)

        self.assertEqual("read_task-plan_1", schemas[0]["function"]["name"])

    def test_history_tool_calls_use_the_same_wire_name_as_the_schemas(self) -> None:
        handler = object.__new__(OpenAIHandler)
        tools = [Tool(MCP_NAME, "login", ToolSchema(), lambda: None)]
        wire_name = handler.prepare_tools(tools)[0]["function"]["name"]

        normalized = handler._normalize_messages([{
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": MCP_NAME, "arguments": {"user": "a"}}],
        }])

        function = normalized[0]["tool_calls"][0]["function"]
        self.assertEqual(wire_name, function["name"])
        self.assertEqual({"user": "a"}, json.loads(function["arguments"]))

    def test_normalize_completion_response_decodes_wire_names(self) -> None:
        handler = object.__new__(OpenAIHandler)

        calls = handler._normalize_openai_tool_calls({
            "tool_calls": [{
                "id": "c1",
                "function": {"name": encode_tool_name(MCP_NAME), "arguments": "{}"},
            }],
        })

        self.assertEqual([MCP_NAME], [call.name for call in calls])
        self.assertEqual(["c1"], [call.call_id for call in calls])

    def test_stream_payload_keeps_the_wire_name_for_the_central_decode(self) -> None:
        handler = object.__new__(OpenAIHandler)
        stream = [{
            "choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "c1",
                "function": {"name": MCP_WIRE, "arguments": json.dumps({"user": "a"})},
            }]}}],
        }]

        text = "".join(handler.iter_stream_text(stream, output_reasoning=False))
        payload = json.loads(text.split("\n<tool_call>\n")[1].split("\n</tool_call>\n")[0])

        # The streaming consumer decodes once; a handler-side decode here would
        # be a second, lossy decode for escaped names.
        self.assertEqual(MCP_WIRE, payload["name"])
        self.assertEqual({"user": "a"}, payload["arguments"])
        self.assertEqual(MCP_NAME, decode_tool_name(payload["name"]))

    def test_request_local_name_map_plumbing_is_gone(self) -> None:
        handler = object.__new__(OpenAIHandler)

        self.assertFalse(hasattr(handler, "prepare_tools_with_mapping"))
        self.assertFalse(hasattr(handler, "_wire_tool_name"))
        with self.assertRaises(TypeError):
            list(handler.iter_stream_text(
                [], output_reasoning=False, wire_name_to_internal_name={MCP_WIRE: MCP_NAME},
            ))


if __name__ == "__main__":
    unittest.main()
