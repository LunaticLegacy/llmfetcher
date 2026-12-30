"""Offline protocol tests for the Codex App Server connector."""

from __future__ import annotations

import threading
from collections import deque
from unittest.mock import patch

from llmfetcher.fetcher_handlers.codex_app_server import (
    CodexAppServerError,
    CodexAppServerHandler,
)
from llmfetcher.llm_fetcher import LLMFetcher
from llmfetcher.llm_types import LLMBackendConfig


class FakeSocket:
    def __init__(self, messages):
        self.messages = deque(messages)
        self.sent = []
        self.closed = False
        self.recv_count = 0

    def send(self, value):
        import json
        self.sent.append(json.loads(value))

    def recv(self, timeout=None):
        del timeout
        self.recv_count += 1
        if not self.messages:
            raise RuntimeError("no more fake messages")
        return self.messages.popleft()

    def close(self):
        self.closed = True


HANDSHAKE = [
    '{"id":1,"result":{}}',
    '{"id":2,"result":{"thread":{"id":"thr-1"}}}',
]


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


def test_foreign_response_id_is_not_answered_with_an_error_frame():
    """Only a message carrying both a method and an id is a server request."""
    fake = FakeSocket(HANDSHAKE + [
        '{"id":3,"result":{"turn":{"id":"turn-1"}}}',
        '{"id":77,"result":{"unexpected":true}}',
        '{"id":99,"method":"item/commandExecution/requestApproval","params":{}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"ok"}}',
        '{"method":"turn/completed","params":{}}',
    ])
    handler = _handler()
    with patch("websockets.sync.client.connect", return_value=fake):
        raw = handler.create_completion(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2, max_tokens=10, stream=True,
        )
        assert list(handler.iter_stream_text(raw, output_reasoning=False)) == ["ok"]
    assert [item["id"] for item in fake.sent if "error" in item] == [99]
    assert all(item.get("id") != 77 for item in fake.sent)


def test_concurrent_turns_are_single_flight_and_never_cross():
    """A second concurrent turn waits for the first instead of stealing it.

    Turn A parks inside its consumer loop after the first delta - no lock is
    held there, which is exactly the window in which a second turn can run.
    Without a single-flight lease, turn B consumes turn A's remaining
    notifications and turn A consumes turn B's, so text, usage and completion
    state all cross over.
    """
    socket = FakeSocket(HANDSHAKE + [
        '{"id":3,"result":{"turn":{"id":"turn-a"}}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"A1"}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"A2"}}',
        '{"method":"turn/completed","params":{"turn":{"usage":{"input_tokens":10,"output_tokens":1,"total_tokens":11}}}}',
        '{"id":4,"result":{"turn":{"id":"turn-b"}}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"B1"}}',
        '{"method":"turn/completed","params":{"turn":{"usage":{"input_tokens":20,"output_tokens":2,"total_tokens":22}}}}',
    ])
    handler = _handler()
    chunks = {}
    responses = {}
    errors = []
    parked = threading.Event()
    resume = threading.Event()
    second_done = threading.Event()

    def run(name, prompt):
        try:
            raw = handler.create_completion(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2, max_tokens=10, stream=False,
            )
            responses[name] = raw
            collected = []
            for chunk in handler.iter_stream_text(raw, output_reasoning=False):
                collected.append(chunk)
                if name == "a" and len(collected) == 1:
                    # Park turn A in its consumer: every lock is released here.
                    parked.set()
                    resume.wait(10)
            chunks[name] = collected
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append((name, exc))
        finally:
            if name == "b":
                second_done.set()

    with patch("websockets.sync.client.connect", return_value=socket):
        first = threading.Thread(target=run, args=("a", "first"))
        first.start()
        assert parked.wait(10)
        second = threading.Thread(target=run, args=("b", "second"))
        second.start()
        # Turn B must not touch the shared socket while turn A still owns it.
        assert not second_done.wait(0.3)
        assert socket.recv_count == 4
        resume.set()
        first.join(10)
        second.join(10)

    assert errors == []
    assert chunks["a"] == ["A1", "A2"]
    assert chunks["b"] == ["B1"]
    assert responses["a"].text == "A1A2"
    assert responses["b"].text == "B1"
    assert responses["a"].usage == {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}
    assert responses["b"].usage == {"input_tokens": 20, "output_tokens": 2, "total_tokens": 22}
    assert responses["a"].completed
    assert responses["b"].completed
    assert [item["method"] for item in socket.sent] == [
        "initialize", "initialized", "thread/start", "turn/start", "turn/start",
    ]
    assert [
        item["params"]["input"][0]["text"]
        for item in socket.sent
        if item["method"] == "turn/start"
    ] == ["first", "second"]


def test_response_is_bound_to_the_generation_it_was_created_for():
    """A response created for a closed connection never reads a newer socket."""
    first = FakeSocket(HANDSHAKE + ['{"id":3,"result":{"turn":{"id":"turn-a"}}}'])
    second = FakeSocket([
        '{"id":4,"result":{}}',
        '{"id":5,"result":{"thread":{"id":"thr-1"}}}',
        '{"id":6,"result":{"turn":{"id":"turn-b"}}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"B1"}}',
        '{"method":"turn/completed","params":{}}',
        '{"method":"item/agentMessage/delta","params":{"delta":"LEFTOVER"}}',
    ])
    handler = _handler()
    with patch("websockets.sync.client.connect", return_value=first):
        stale = handler.create_completion(
            messages=[{"role": "user", "content": "first"}],
            temperature=0.2, max_tokens=10, stream=True,
        )
        handler.close()
    with patch("websockets.sync.client.connect", return_value=second):
        fresh = handler.create_completion(
            messages=[{"role": "user", "content": "second"}],
            temperature=0.2, max_tokens=10, stream=True,
        )
        assert list(handler.iter_stream_text(fresh, output_reasoning=False)) == ["B1"]
    consumed = second.recv_count
    try:
        list(handler.iter_stream_text(stale, output_reasoning=False))
        raise AssertionError("a response bound to a closed connection must fail")
    except CodexAppServerError:
        pass
    assert stale.text == ""
    assert second.recv_count == consumed


def test_abort_during_connect_never_publishes_the_new_socket():
    """An abort that lands inside ``connect()`` must not resurrect a socket."""
    handler = _handler()
    stale = FakeSocket([])
    connecting = threading.Event()
    release = threading.Event()

    def connect(*args, **kwargs):
        del args, kwargs
        connecting.set()
        release.wait(10)
        return stale

    errors = []

    def run():
        try:
            handler.create_completion(
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.2, max_tokens=10, stream=True,
            )
        except Exception as exc:
            errors.append(exc)

    with patch("websockets.sync.client.connect", side_effect=connect):
        worker = threading.Thread(target=run)
        worker.start()
        assert connecting.wait(10)
        assert handler.abort_active_request() is True
        release.set()
        worker.join(10)

    assert stale.closed
    assert stale.sent == []
    assert handler._socket is None
    assert len(errors) == 1 and isinstance(errors[0], CodexAppServerError)

    # The abort released the active-turn lease, so the next request reconnects
    # instead of blocking forever behind the aborted one.
    fresh = FakeSocket(HANDSHAKE + [
        '{"id":3,"result":{"turn":{"id":"turn-1"}}}',
        '{"method":"turn/completed","params":{}}',
    ])
    with patch("websockets.sync.client.connect", return_value=fresh):
        raw = handler.create_completion(
            messages=[{"role": "user", "content": "again"}],
            temperature=0.2, max_tokens=10, stream=False,
        )
        assert handler.normalize_completion_response(raw).content == ""
    assert [item["method"] for item in fresh.sent] == [
        "initialize", "initialized", "thread/start", "turn/start",
    ]


def test_abort_active_requests_counts_the_websocket_handler():
    backend = LLMBackendConfig(
        "codex", "codex", "gpt-5-codex", api_key="", api_url="ws://127.0.0.1:8770"
    )
    fetcher = LLMFetcher([backend])
    assert fetcher.abort_active_requests() == 1
