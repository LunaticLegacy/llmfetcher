"""Native wire payloads, reference persistence and observer byte isolation."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock

from llmfetcher.multimodal import UserMessage, ImageToolResult, bounded_resolver
from llmfetcher.llm_types import (
    AssistantContextItem,
    AssistantTurnInput,
    LLMBackendConfig,
    LLMOutput,
    LLMToolCall,
    TokenUsage,
    Tool,
    ToolCallInput,
    ToolResultInput,
    ToolSchema,
)
from llmfetcher.llm_fetcher import LLMFetcher
from llmfetcher.context_handlers.linear import ContextHandlerLinear
from llmfetcher.context_handlers.linear.codec import context_item_to_dict
from llmfetcher.fetcher_handlers.openai import OpenAIHandler
from llmfetcher.fetcher_handlers.anthropic import AnthropicHandler
from llmfetcher.tool_name_registry import decode_tool_name

REF = {'attachment_id': 'img_test', 'media_type': 'image/png', 'detail': 'high'}
DATA = 'c2VjcmV0LWltYWdl'


class NativeVisionTests(unittest.TestCase):
    def context(self):
        context = ContextHandlerLinear(MagicMock())
        context.add_user_message(UserMessage('Inspect', [REF]))
        context.add_assistant_message(
            AssistantTurnInput(
                content='',
                reasoning='',
                tool_calls=(
                    ToolCallInput(call_id='a', name='view_image', arguments={}),
                    ToolCallInput(call_id='b', name='other', arguments={}),
                ),
                usage=TokenUsage(),
                model_duration_ms=None,
                round_duration_ms=None,
                created_at=None,
            ),
            (
                ToolResultInput(
                    call_id='a', tool_name='view_image', output='Opened image',
                    images=(REF,), ok=True, duration_ms=1, created_at=None,
                ),
                ToolResultInput(
                    call_id='b', tool_name='other', output='done',
                    images=(), ok=True, duration_ms=1, created_at=None,
                ),
            ),
        )
        return context

    def handler(self, cls):
        handler = object.__new__(cls)
        handler.fetcher = SimpleNamespace(image_resolver=MagicMock(return_value={
            'media_type': 'image/png', 'data': DATA}))
        handler.backend = LLMBackendConfig('fake', 'openai' if cls is OpenAIHandler else 'anthropic', 'model')
        handler.client = MagicMock()
        return handler

    def test_openai_both_dispatch_modes_and_tool_order(self):
        for streaming in [False, True]:
            handler = self.handler(OpenAIHandler)
            messages = [message.to_dict() for message in self.context().build_messages()]
            handler.create_completion(messages=messages, temperature=0.5, max_tokens=100, stream=streaming)
            wire = handler.client.chat.completions.create.call_args.kwargs['messages']
            self.assertEqual([m['role'] for m in wire], ['user', 'assistant', 'tool', 'tool', 'user'])
            self.assertEqual(wire[0]['content'][1]['image_url']['url'], 'data:image/png;base64,' + DATA)
            self.assertEqual(wire[0]['content'][1]['image_url']['detail'], 'high')
            self.assertEqual(wire[1]['tool_calls'][0]['function']['name'], 'view_image')
            self.assertNotIn(DATA, json.dumps(messages))
            self.assertEqual(messages[0]['images'], [REF])

    def test_anthropic_native_tool_use_and_image_result(self):
        for streaming in [False, True]:
            handler = self.handler(AnthropicHandler)
            handler.create_completion(
                messages=[message.to_dict() for message in self.context().build_messages()],
                temperature=0.5, max_tokens=100, stream=streaming)
            wire = handler.client.messages.create.call_args.kwargs['messages']
            self.assertEqual(wire[0]['content'][1]['source'], {'type': 'base64', 'media_type': 'image/png', 'data': DATA})
            self.assertEqual(wire[1]['content'][0]['type'], 'tool_use')
            self.assertEqual(wire[2]['content'][0]['tool_use_id'], 'a')
            self.assertEqual(wire[2]['content'][0]['content'][1]['type'], 'image')

    def test_anthropic_sdk_without_temperature_uses_extra_body_for_custom_endpoint(self):
        calls = []

        def create(*, model, messages, max_tokens, stream=False, extra_body=None, **kwargs):
            calls.append({
                'model': model,
                'messages': messages,
                'max_tokens': max_tokens,
                'stream': stream,
                'extra_body': extra_body,
                'kwargs': kwargs,
            })
            return object()

        handler = self.handler(AnthropicHandler)
        handler.backend = LLMBackendConfig(
            'fake', 'anthropic', 'deepseek-flash', api_url='https://api.deepseek.com/anthropic'
        )
        handler.client.messages.create = create
        handler.create_completion(
            messages=[{'role': 'user', 'content': 'hello'}],
            temperature=0.2,
            max_tokens=16,
            stream=False,
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['extra_body'], {'temperature': 0.2})
        self.assertNotIn('temperature', calls[0]['kwargs'])

    def test_anthropic_sdk_without_temperature_omits_it_for_native_endpoint(self):
        calls = []

        def create(*, model, messages, max_tokens, stream=False, **kwargs):
            calls.append(kwargs)
            return object()

        handler = self.handler(AnthropicHandler)
        handler.client.messages.create = create
        handler.create_completion(
            messages=[{'role': 'user', 'content': 'hello'}],
            temperature=0.2,
            max_tokens=16,
            stream=False,
        )

        self.assertEqual(len(calls), 1)
        self.assertNotIn('temperature', calls[0])

    def test_anthropic_tool_names_are_openai_compatible(self):
        handler = self.handler(AnthropicHandler)
        tools = [Tool('plugin.gzctf.gzctf_login', 'login', ToolSchema(), lambda: None)]

        schemas = handler.prepare_tools(tools)

        wire_name = schemas[0]['name']
        self.assertRegex(wire_name, r'^[a-zA-Z0-9_-]+$')
        self.assertEqual('plugin__gzctf__gzctf_login', wire_name)
        self.assertEqual(tools[0].name, decode_tool_name(wire_name))

    def test_checkpoint_and_archive_keep_only_references(self):
        context = self.context()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'context.json'
            self.assertTrue(context.save(path))
            loaded = ContextHandlerLinear(MagicMock())
            self.assertTrue(loaded.load(path))
            self.assertEqual(loaded.messages[0].images, (REF,))
            assistant = loaded.messages[1]
            self.assertIsInstance(assistant, AssistantContextItem)
            assert isinstance(assistant, AssistantContextItem)
            result_id = assistant.tool_calls[0].result_id
            assert result_id is not None
            self.assertEqual(loaded.resolve_tool_result(result_id).images, (REF,))
            self.assertEqual(loaded.build_messages(), context.build_messages())
            serialized = json.dumps(context_item_to_dict(context.messages[1]))
            self.assertNotIn(DATA, serialized)

    def test_preview_never_resolves_bytes_and_rejects_unsupported(self):
        handler = self.handler(OpenAIHandler)
        fetcher = object.__new__(LLMFetcher)
        fetcher._handler_for_backend = lambda backend: handler
        _, snapshot = fetcher._prepare_backend_request(
            handler.backend,
            [message.to_dict() for message in self.context().build_messages()],
            0.5, 100, None, False)
        handler.fetcher.image_resolver.assert_not_called()
        self.assertNotIn(DATA, json.dumps(snapshot.to_dict()))
        handler.backend.provider = 'litellm'
        with self.assertRaisesRegex(ValueError, 'does not support'):
            fetcher._prepare_backend_request(
                handler.backend,
                [message.to_dict() for message in self.context().build_messages()],
                0.5, 100, None, False)

    def test_validation_missing_resolver_and_request_budget(self):
        with self.assertRaises(ValueError):
            UserMessage('', [{**REF, 'data': DATA}])
        resolver = bounded_resolver(lambda ref: {'media_type': 'image/png', 'data': 'a' * (8 * 1024 * 1024)})
        for _ in range(3):
            resolver(REF)
        with self.assertRaisesRegex(ValueError, '20 MiB'):
            resolver(REF)
        handler = self.handler(OpenAIHandler)
        handler.fetcher.image_resolver = None
        with self.assertRaisesRegex(ValueError, 'image_resolver'):
            handler.create_completion(
                messages=[message.to_dict() for message in self.context().build_messages()],
                temperature=0.5, max_tokens=100, stream=False)
        handler.client.chat.completions.create.assert_not_called()


    def test_image_only_turn_survives_linear_checkpoint(self):
        context = ContextHandlerLinear(MagicMock())
        context.add_user_message(UserMessage('', [REF]))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'context.json'
            self.assertTrue(context.save(path))
            loaded = ContextHandlerLinear(MagicMock())
            self.assertTrue(loaded.load(path))
            self.assertEqual(loaded.messages[0].images, (REF,))
            self.assertEqual(loaded.messages[0].content, '')

    def test_compaction_preview_keeps_marker_never_bytes(self):
        preview = self.context().compaction_request_preview()
        self.assertIn('img_test', preview.text)
        self.assertNotIn(DATA, preview.text)

    def test_graph_handler_preserves_image_references(self):
        from llmfetcher.graph_memory.handler import GraphContextHandler
        handler = GraphContextHandler(
            compacting_fetcher=MagicMock(),
            retrieval_trigger='manual',
        )
        handler.add_user_message(UserMessage('Inspect', [REF]))
        self.assertEqual(handler._pending[0].images, (REF,))
        self.assertEqual(handler.linear.messages[0].images, (REF,))

    def test_graph_builder_keeps_image_only_turn_reachable(self):
        from llmfetcher.graph_memory.builder import GraphBuilder
        from llmfetcher.graph_memory.graph_store import GraphStore
        from llmfetcher.llm_types import ContextItemId, UserContextItem
        builder = GraphBuilder(GraphStore(), fetcher=None)
        transcript = builder._render_transcript([
            UserContextItem(
                item_id=ContextItemId('item-1'),
                timeline=1,
                content='',
                images=(REF,),
            )
        ], {})
        self.assertIn('img_test', transcript)
        self.assertNotIn(DATA, transcript)

    def test_archive_retrieval_surfaces_reference_markers(self):
        from llmfetcher.context_handlers.archive_retrieval import retrieve_archive
        from llmfetcher.llm_types import ContextItemId, UserContextItem
        record = UserContextItem(
            item_id=ContextItemId('item-2'),
            timeline=2,
            content='',
            images=(REF,),
        )
        result = retrieve_archive('img_test', [record], store=ContextHandlerLinear(MagicMock()))
        self.assertTrue(result.evidence)
        self.assertIn('img_test', result.evidence[0].text)
        self.assertNotIn(DATA, result.evidence[0].text)

    def test_retrieved_archival_keeps_reference_markers(self):
        from llmfetcher.context_handlers.retrieved import RetrievedContextHandler
        handler = RetrievedContextHandler(
            tlb_fetcher=MagicMock(),
            compacting_fetcher=MagicMock(),
            retrieval_trigger='manual',
            archive_scope='none',
        )
        handler.add_user_message(UserMessage('Inspect', [REF]))
        text = handler._export_archival_state()
        self.assertIn('img_test', text)
        self.assertNotIn(DATA, text)


class SteeringImageTests(unittest.TestCase):
    """Agent steering keeps image references when appending user messages."""

    def test_apply_steers_preserves_images(self) -> None:
        from llmfetcher.agent import Agent

        class _Steering(str):
            def __new__(cls, text: str, images: list[dict[str, object]]) -> "_Steering":
                value = super().__new__(cls, text)
                value.images = images
                return value

        context = ContextHandlerLinear(MagicMock())
        agent = SimpleNamespace(context_handler=context)
        image_only = _Steering('', [REF])
        text_only = 'plain'

        messages = Agent._apply_steers(agent, [image_only, text_only])

        self.assertEqual(messages, ['', 'plain'])
        built = context.build_messages()
        self.assertEqual(len(built), 2)
        self.assertEqual(built[0].content, '')
        self.assertEqual(list(built[0].images), [REF])
        self.assertEqual(built[1].content, 'plain')
        self.assertEqual(list(built[1].images), [])


if __name__ == '__main__':
    unittest.main()
