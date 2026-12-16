"""Codex App Server JSON-RPC handler over WebSocket."""

from __future__ import annotations

import json
import threading
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlparse

from ..llm_types import LLMOutput, LLMToolCall
from .base import LLMBackendHandler, ToolDefinition, ToolSchemaDict


class CodexAppServerError(RuntimeError):
    """Raised when the Codex App Server protocol exchange fails."""


class CodexAppServerResponse:
    """One turn response bound to its WebSocket and request metadata."""

    def __init__(self, handler: "CodexAppServerHandler", socket: Any, request_id: int) -> None:
        self.handler = handler
        self.socket = socket
        self.request_id = request_id
        self.events: list[Mapping[str, Any]] = []
        self.completed = False
        self.text = ""
        self.saw_text_delta = False
        self.tool_calls: list[LLMToolCall] = []
        self.usage: Mapping[str, Any] | None = None

    def __iter__(self):
        yield from self.handler._consume(self)


class CodexAppServerHandler(LLMBackendHandler):
    """Drive Codex through its bidirectional App Server WebSocket protocol."""

    provider_names = frozenset({"codex"})
    selection_priority = 40

    @classmethod
    def supports_backend(cls, backend) -> bool:
        return backend.provider == "codex" and urlparse(str(backend.api_url or "")).scheme in {"ws", "wss"}

    def __init__(self, fetcher, backend):
        super().__init__(fetcher, backend)
        self._socket: Any = None
        self._thread_id: str | None = None
        self._next_id = 1
        self._lock = threading.RLock()

    def _connect(self) -> Any:
        if self._socket is not None:
            return self._socket
        try:
            from websockets.sync.client import connect
        except ImportError as exc:  # pragma: no cover - dependency packaging guard
            raise CodexAppServerError("Codex WebSocket support requires the websockets package.") from exc
        headers = None
        if self.backend.api_key:
            headers = {"Authorization": f"Bearer {self.backend.api_key}"}
        try:
            self._socket = connect(
                str(self.backend.api_url),
                additional_headers=headers,
                open_timeout=self.backend.timeout,
                close_timeout=self.backend.timeout,
            )
        except Exception as exc:
            raise CodexAppServerError(f"Unable to connect to Codex App Server: {exc}") from exc
        try:
            self._request("initialize", {
                "clientInfo": {
                    "name": "pofp",
                    "title": "POFP",
                    "version": "1.0.0",
                },
            })
            self._notify("initialized", {})
        except Exception:
            self.close()
            raise
        return self._socket

    def _id(self) -> int:
        value = self._next_id
        self._next_id += 1
        return value

    def _send(self, message: Mapping[str, Any]) -> None:
        if self._socket is None:
            raise CodexAppServerError("Codex App Server is not connected.")
        self._socket.send(json.dumps(message, ensure_ascii=False, separators=(",", ":")))

    def _request(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        request_id = self._id()
        self._send({"method": method, "id": request_id, "params": dict(params)})
        while True:
            message = self._recv()
            if message.get("id") != request_id:
                self._handle_server_request(message)
                continue
            if "error" in message:
                raise CodexAppServerError(f"Codex App Server rejected {method}.")
            result = message.get("result")
            if not isinstance(result, Mapping):
                raise CodexAppServerError(f"Codex App Server returned an invalid {method} result.")
            return result

    def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._send({"method": method, "params": dict(params)})

    def _recv(self) -> Mapping[str, Any]:
        if self._socket is None:
            raise CodexAppServerError("Codex App Server is not connected.")
        try:
            raw = self._socket.recv(timeout=self.backend.timeout)
        except TypeError:
            raw = self._socket.recv()
        except Exception as exc:
            raise CodexAppServerError(f"Codex App Server receive failed: {exc}") from exc
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise CodexAppServerError("Codex App Server returned invalid JSON.") from exc
        if not isinstance(value, Mapping):
            raise CodexAppServerError("Codex App Server returned a non-object message.")
        return value

    def _handle_server_request(self, message: Mapping[str, Any]) -> None:
        """Reject approval/elicitation requests so turns cannot hang silently."""
        request_id = message.get("id")
        if request_id is None:
            return
        self._send({
            "id": request_id,
            "error": {"code": -32000, "message": "POFP does not support Codex server-initiated requests."},
        })

    @staticmethod
    def _text_from_item(item: object) -> str:
        if not isinstance(item, Mapping):
            return ""
        if item.get("type") in {"agentMessage", "agent_message"}:
            value = item.get("text") or item.get("content")
            return str(value) if isinstance(value, str) else ""
        return ""

    def _ensure_thread(self, messages: Sequence[Mapping[str, Any]]) -> None:
        if self._thread_id:
            return
        params: dict[str, Any] = {"model": self.backend.model}
        extra = self.backend.extra or {}
        for key in ("cwd", "approvalPolicy", "sandbox", "personality", "developerInstructions"):
            if key in extra:
                params[key] = extra[key]
        if "developerInstructions" not in params:
            instructions = [
                str(message.get("content"))
                for message in messages
                if message.get("role") == "system" and isinstance(message.get("content"), str)
            ]
            if instructions:
                params["developerInstructions"] = "\n\n".join(instructions)
        result = self._request("thread/start", params)
        thread = result.get("thread")
        if not isinstance(thread, Mapping) or not isinstance(thread.get("id"), str):
            raise CodexAppServerError("Codex App Server did not return a thread id.")
        self._thread_id = thread["id"]

    @staticmethod
    def _latest_user_input(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        for message in reversed(messages):
            if message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str) and content:
                    return [{"type": "text", "text": content}]
        return [{"type": "text", "text": ""}]

    def create_completion(self, *, messages, temperature: float, max_tokens: int, stream: bool,
                          tools=None, thinking_mode: str = "auto", reasoning_effort: str = "auto"):
        del temperature, max_tokens, stream, tools, thinking_mode, reasoning_effort
        with self._lock:
            socket = self._connect()
            self._ensure_thread(messages)
            request_id = self._id()
            params: dict[str, Any] = {
                "threadId": self._thread_id,
                "input": self._latest_user_input(messages),
            }
            self._send({"method": "turn/start", "id": request_id, "params": params})
            return CodexAppServerResponse(self, socket, request_id)

    def _consume(self, response: CodexAppServerResponse) -> Iterable[str]:
        with self._lock:
            while not response.completed:
                message = self._recv()
                response.events.append(message)
                if message.get("id") == response.request_id and "error" in message:
                    raise CodexAppServerError("Codex App Server rejected turn/start.")
                if message.get("id") is not None and message.get("id") != response.request_id:
                    self._handle_server_request(message)
                    continue
                method = message.get("method")
                params = message.get("params")
                params = params if isinstance(params, Mapping) else {}
                if method in {"item/agentMessage/delta", "item/agent_message/delta"}:
                    delta = params.get("delta") or params.get("text")
                    if isinstance(delta, str) and delta:
                        response.text += delta
                        response.saw_text_delta = True
                        yield delta
                elif method in {"item/completed", "item/agentMessage/completed", "item/agent_message/completed"}:
                    item = params.get("item")
                    if not response.saw_text_delta:
                        response.text += self._text_from_item(item)
                elif method == "turn/completed":
                    turn = params.get("turn")
                    if isinstance(turn, Mapping) and isinstance(turn.get("usage"), Mapping):
                        response.usage = turn["usage"]
                    response.completed = True
                # The immediate response to turn/start only acknowledges the
                # request. Completion is signalled by turn/completed.
            return

    def normalize_completion_response(self, response) -> LLMOutput:
        if not isinstance(response, CodexAppServerResponse):
            raise CodexAppServerError("Invalid Codex App Server response object.")
        for _ in response:
            pass
        return LLMOutput(
            content=response.text,
            provider=self.backend.provider,
            backend_name=self.backend.name,
            model=self.backend.model,
            role="assistant",
            tool_calls=response.tool_calls,
            stop_reason="completed",
            usage=self.normalize_usage(response.usage),
        )

    def iter_stream_text(self, response, *, output_reasoning: bool, usage_capture=None) -> Iterable[str]:
        del output_reasoning
        for chunk in response:
            yield chunk
        if usage_capture is not None and response.usage:
            usage_capture.merge(response.usage)

    def close(self) -> None:
        socket, self._socket = self._socket, None
        self._thread_id = None
        if socket is not None:
            try:
                socket.close()
            except Exception:
                pass

    def abort_active_request(self) -> None:
        self.close()

    def prepare_tools(self, tools: Optional[Sequence[ToolDefinition]]) -> Optional[list[ToolSchemaDict]]:
        # App Server owns Codex tools; llmfetcher function schemas are not sent.
        del tools
        return None

