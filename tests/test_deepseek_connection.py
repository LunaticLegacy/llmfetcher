"""DeepSeek endpoint and retry configuration regressions."""

from __future__ import annotations

import unittest

from llmfetcher.fetcher_handlers.deepseek import DeepSeekHandler
from llmfetcher.fetcher_handlers.openai import OpenAIHandler
from llmfetcher.llm_fetcher import LLMFetcher
from llmfetcher.llm_types import LLMBackendConfig


class DeepSeekConnectionTests(unittest.TestCase):
    def test_deepseek_without_url_uses_deepseek_endpoint_and_one_sdk_attempt(self) -> None:
        fetcher = LLMFetcher([
            LLMBackendConfig("deepseek", "deepseek", "deepseek-chat", api_key="test")
        ])

        handler = fetcher.handlers["deepseek"]
        self.assertIsInstance(handler, DeepSeekHandler)
        self.assertEqual(str(handler.client.base_url), "https://api.deepseek.com")
        self.assertEqual(handler.client.max_retries, 0)

    def test_custom_deepseek_endpoint_is_preserved(self) -> None:
        fetcher = LLMFetcher([
            LLMBackendConfig(
                "gateway", "openai", "deepseek-chat", api_key="test",
                api_url="https://gateway.example/v1",
            )
        ])

        handler = fetcher.handlers["gateway"]
        self.assertIsInstance(handler, DeepSeekHandler)
        self.assertEqual(str(handler.client.base_url), "https://gateway.example/v1/")
        self.assertEqual(handler.client.max_retries, 0)

    def test_generic_openai_keeps_sdk_retry_default(self) -> None:
        fetcher = LLMFetcher([
            LLMBackendConfig("openai", "openai", "gpt-4o", api_key="test")
        ])

        handler = fetcher.handlers["openai"]
        self.assertIsInstance(handler, OpenAIHandler)
        self.assertEqual(str(handler.client.base_url), "https://api.openai.com/v1/")
        self.assertEqual(handler.client.max_retries, 2)


if __name__ == "__main__":
    unittest.main()
