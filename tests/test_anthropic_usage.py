"""Anthropic cache accounting without changing the shared TokenUsage model."""
from collections import UserDict
from types import SimpleNamespace
import unittest

from llmfetcher.fetcher_handlers.anthropic import AnthropicHandler
from llmfetcher.fetcher_handlers.openai import OpenAIHandler
from llmfetcher.llm_fetcher import StreamUsageCapture
from llmfetcher.llm_types import TokenUsage


class AnthropicUsageTests(unittest.TestCase):
    def setUp(self):
        self.handler=AnthropicHandler.__new__(AnthropicHandler)
        self.handler.backend=SimpleNamespace(provider="anthropic",name="test",model="test-model")

    def assert_usage(self,raw,input_tokens,output_tokens,cached_tokens):
        result=self.handler.normalize_usage(raw)
        self.assertIsInstance(result,TokenUsage)
        self.assertEqual(result.input_tokens,input_tokens)
        self.assertEqual(result.output_tokens,output_tokens)
        self.assertEqual(result.total_tokens,input_tokens+output_tokens)
        self.assertEqual(result.cached_tokens,cached_tokens)
        return result

    def test_reads_and_writes_are_input_but_only_reads_are_hits(self):
        raw={'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':900,'cache_creation_input_tokens':200}
        result=self.assert_usage(raw,1200,20,900)
        self.assertEqual(result.cache_hit_rate,75.0)
        self.assertEqual(raw['input_tokens'],100)

    def test_cache_creation_is_not_a_cache_hit_and_ttl_details_are_not_added_twice(self):
        raw={'input_tokens':100,'output_tokens':20,'cache_creation_input_tokens':200,
             'cache_read_input_tokens':0,'cache_creation':{'ephemeral_5m_input_tokens':150,'ephemeral_1h_input_tokens':50}}
        self.assert_usage(raw,300,20,0)

    def test_deepseek_messages_zero_creation(self):
        result=self.assert_usage({'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':900,'cache_creation_input_tokens':0},1000,20,900)
        self.assertEqual(result.cache_hit_rate,90.0)

    def test_sdk_models_attribute_objects_and_mappings(self):
        raw={'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':900,'cache_creation_input_tokens':200}
        class Usage:
            def model_dump(self):return dict(raw)
        for value in [Usage(),SimpleNamespace(**raw),UserDict(raw)]:
            with self.subTest(value=type(value).__name__):self.assert_usage(value,1200,20,900)

    def test_missing_or_null_cache_fields_preserve_existing_zero_defaults(self):
        self.assert_usage(None,0,0,0)
        self.assert_usage({},0,0,0)
        self.assert_usage({'input_tokens':100,'output_tokens':20},100,20,0)
        self.assert_usage({'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':None,'cache_creation_input_tokens':None},100,20,0)

    def test_anthropic_fields_win_over_generic_cached_and_total_aliases(self):
        result=self.assert_usage({'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':900,
            'cache_creation_input_tokens':200,'cached_tokens':9999,'total_tokens':120,
            'output_tokens_details':{'reasoning_tokens':5}},1200,20,900)
        self.assertEqual(result.reasoning_tokens,5)

    def test_streamed_snapshots_match_nonstreamed_usage(self):
        capture=StreamUsageCapture()
        chunks=[{'type':'message_start','message':{'usage':{'input_tokens':100,'cache_read_input_tokens':900,'cache_creation_input_tokens':200,'output_tokens':0}}},
                {'type':'message_delta','usage':{'output_tokens':10}},
                {'type':'message_delta','usage':{'output_tokens':20}}]
        list(self.handler.iter_stream_text(chunks,output_reasoning=False,usage_capture=capture))
        streamed=self.assert_usage(capture.raw,1200,20,900)
        normal=self.handler.normalize_completion_response({'content':[{'type':'text','text':'OK'}],
            'usage':{'input_tokens':100,'output_tokens':20,'cache_read_input_tokens':900,'cache_creation_input_tokens':200}})
        self.assertEqual(normal.usage,streamed)

    def test_openai_input_already_includes_cached_tokens(self):
        handler=OpenAIHandler.__new__(OpenAIHandler)
        result=handler.normalize_usage({'prompt_tokens':1000,'completion_tokens':20,'total_tokens':1020,
            'prompt_tokens_details':{'cached_tokens':900}})
        self.assertEqual((result.input_tokens,result.total_tokens,result.cached_tokens),(1000,1020,900))

    def test_whitespace_only_tool_argument_fragments_are_preserved(self):
        chunks=[{'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'t1','name':'file_write','input':{}}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'{"content": "abc'}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':' '}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'\u4e2d\u6587"}'}}]
        out=''.join(self.handler.iter_stream_text(chunks,output_reasoning=False))
        self.assertIn('abc \u4e2d\u6587',out)
