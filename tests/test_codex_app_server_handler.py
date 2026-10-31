"""Offline protocol tests for the Codex App Server connector."""

from __future__ import annotations

from collections import deque
from unittest.mock import patch

from llmfetcher.fetcher_handlers.codex_app_server import CodexAppServerHandler
from llmfetcher.llm_fetcher import LLMFetcher
from llmfetcher.llm_types import LLMBackendConfig


class FakeSocket:
    def __init__(self, messages):
        self.messages = deque(messages)
        self.sent = []
        self.closed = False

    def send(self, value):
        import json
        self.sent.append(json.loads(value))

    def recv(self, timeout=None):
        del timeout
        if not self.messages:
            raise RuntimeError("no more fake messages")
        return self.messages.popleft()

    def close(self):
        self.closed = True


def _handler():
    backend = LLMBackendConfig(
        "codex", "codex", "gpt-5-codex", api_key="", api_url="ws://127.0.0.1:8770"
    )
    fetcher = LLMFetcher([backend])
    return fetcher.handlers["codex"]


def test_websocket_codex_handler_is_selected_and_reuses_thread():
    fake = FakeSocket([
        '{"id":1,"result":{}}',
        '{"id":2,"result":{"thread":{"id":"thr-1"}}}',
        '{"id":3,"result":{"turn":{"id":"turn-1"}}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"hello"}}',
        '{"method":"item/completed","params":{"item":{"type":"agentMessage","text":"hello"}}}',
        '{"method":"turn/completed","params":{"turn":{"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}}',
    ])
    handler = _handler()
    assert isinstance(handler, CodexAppServerHandler)
    with patch("websockets.sync.client.connect", return_value=fake):
        raw = handler.create_completion(
            messages=[{"role": "user", "content": "Say hello"}],
            temperature=0.2, max_tokens=10, stream=True,
        )
        assert list(handler.iter_stream_text(raw, output_reasoning=False)) == ["hello"]
    assert [item["method"] for item in fake.sent] == ["initialize", "initialized", "thread/start", "turn/start"]
    assert fake.sent[-1]["params"]["threadId"] == "thr-1"


def test_server_initiated_request_is_rejected_instead_of_hanging():
    fake = FakeSocket([
        '{"id":1,"result":{}}',
        '{"id":2,"result":{"thread":{"id":"thr-1"}}}',
        '{"id":3,"result":{"turn":{"id":"turn-1"}}}',
        '{"id":99,"method":"item/commandExecution/requestApproval","params":{}}',
        '{"method":"turn/completed","params":{}}',
    ])
    handler = _handler()
    with patch("websockets.sync.client.connect", return_value=fake):
        raw = handler.create_completion(
            messages=[{"role": "user", "content": "run it"}],
            temperature=0.2, max_tokens=10, stream=True,
        )
        list(handler.iter_stream_text(raw, output_reasoning=False))
    assert fake.sent[-1]["id"] == 99
    assert "error" in fake.sent[-1]
