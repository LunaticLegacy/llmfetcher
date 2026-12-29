# Agent core: the Agent class and its private helpers.
from __future__ import annotations

from ..multimodal import UserMessage, ImageToolResult, MAX_REQUEST_IMAGES

import threading
import time
import json
import hashlib
import uuid
from dataclasses import asdict, dataclass
from enum import Enum
from typing import List, Any, Optional, Dict, Mapping, Protocol, Callable
from pathlib import Path

from ..llm_fetcher import LLMBackendConfig, LLMFetcher, LLMBackendHandler
from ..llm_types import (
    Tool,
    ToolParameter,
    ToolSchema,
    AssistantTurnInput,
    LLMError,
    LLMOutput,
    LLMRequestCancelled,
    LLMToolCall,
    TokenUsage,
    ToolCallInput,
    ToolResultInput,
    RemoteRequestSnapshot,
)
from ..tool_name_registry import decode_tool_name
from ..tool_handler import ToolHandler
from ..tool_executor import ToolBatchCancelled, ToolExecution, ToolExecutor
from ..context_handlers import (
    ContextHandlerLinear,
    ContextHandler,
    ContextComposer,
    ContextProvider,
)
from ..events import ExecutionEvent, ExecutionHook
from ..usage_ledger import UsageRecord, add_usage, copy_usage
from ..execution import ExecutionController
from .control import AgentRunControl, _supports_force_control
from .errors import AgentRunLimitReached, AgentRunStopped, ContextLoadError, ContextSaveError
from .models import AgentRunOutcome, AgentRunTermination, RequestContent, RequestContentMessage, RequestIndex

def _trace_invocation(method):
    from functools import wraps
    @wraps(method)
    def observed(self, *args, **kwargs):
        previous=getattr(self,'_trace_identity',None)
        try:
            return method(self,*args,**kwargs)
        except BaseException as error:
            if getattr(self,'_trace_identity',None) is not previous:
                stopped=isinstance(error,(AgentRunStopped,LLMRequestCancelled))
                self._emit('agent', self._agent_name_in_graph,
                           'agent:stopped' if stopped else 'agent:failed',
                           'Agent invocation stopped' if stopped else 'Agent invocation failed',
                           data={'error':{'type':type(error).__name__,'message':str(error)}})
            raise
    return observed


class Agent:
    def __init__(
        self,
        llm_fetcher: LLMFetcher,
        *,
        system_prompt: str,
        max_concurrency: int = 3,
        max_context_threshold: int = 262144,
        context_path: Optional[str | Path] = "",
        context_handler: Optional[ContextHandler] = None,
        default_max_rounds: int = 30,
        default_max_tokens: int = 32768,
        default_temperature: float = 0.4,
        enable_stop_turn: bool = False,
        default_stream: bool = False,
        output_reasoning: bool = True,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
        tool_result_context_limit: int = 0,
        tool_result_transformer: Callable[[str, str, str], str] | None = None,
        context_providers: tuple[ContextProvider, ...],
        context_block_order: Mapping[str, int] | None = None,
    ):
        """Initialize one tool-using Agent.

        Args:
            llm_fetcher: Backend dispatcher used for model rounds.
            system_prompt: Instructions supplied to the model.
            max_concurrency: Maximum concurrent tool handlers.
            max_context_threshold: Context size at which compaction starts.
            context_path: Optional persisted context file path.
            context_handler: Optional custom context implementation, such as
                ``RetrievedContextHandler``.
            default_max_rounds: Default maximum model-and-tool steps for a
                ``run`` call that omits ``max_rounds``. ``0`` means unlimited.
            default_max_tokens: Default maximum generated tokens per model
                step for a ``run`` call that omits ``max_tokens``.
            default_temperature: Default sampling temperature for a ``run``
                call that omits ``temperature``.
            enable_stop_turn: Whether to register the reserved native
                ``stop_turn`` control tool. Hosts enable it when their user
                workflow needs a model-visible non-text terminal boundary.
            default_stream: Whether calls omitting ``stream`` should emit
                incremental lifecycle events while preserving final results.
            context_providers: Complete externally supplied context sources
                registered beside the Agent's context handler. The Agent owns
                the only Composer; no sources are inherited from the handler.
            context_block_order: Optional ``ContextBlock.source`` to priority
                overrides. Unmatched sources are ignored, so a saved order
                survives a provider that is no longer present.
            tool_result_transformer: Optional host-owned transformation applied
                to a completed tool result before it enters model context. It
                receives the tool name, call ID, and complete string result.

        Returns:
            None.

        Raises:
            ValueError: If either default execution budget is negative or the
                token budget is not positive.
        """
        if default_max_rounds < 0:
            raise ValueError("default_max_rounds must be zero or greater")
        if default_max_tokens <= 0:
            raise ValueError("default_max_tokens must be greater than zero")
        if isinstance(default_temperature, bool) or not isinstance(default_temperature, (int, float)) or not 0 <= default_temperature <= 2:
            raise ValueError("default_temperature must be between 0 and 2")
        if thinking_mode not in {"auto", "on", "off"}:
            raise ValueError("thinking_mode must be auto, on, or off")
        if reasoning_effort not in {"auto", "low", "medium", "high"}:
            raise ValueError("reasoning_effort must be auto, low, medium, or high")
        if not isinstance(tool_result_context_limit, int) or isinstance(tool_result_context_limit, bool) or tool_result_context_limit < 0:
            raise ValueError("tool_result_context_limit must be a non-negative integer")

        # Initiate the variable.
        self.llm_fetcher = llm_fetcher
        self.system_prompt = system_prompt
        self.max_concurrency = max_concurrency
        self.max_context_threshold = max_context_threshold
        self.context_path = Path(context_path) if context_path else None
        self.default_max_rounds = default_max_rounds
        self.default_max_tokens = default_max_tokens
        self.default_temperature = float(default_temperature)
        self.default_stream = default_stream
        self.output_reasoning = output_reasoning
        self.thinking_mode = thinking_mode
        self.reasoning_effort = reasoning_effort
        self.tool_result_context_limit = tool_result_context_limit
        self.tool_result_transformer = tool_result_transformer

        # Handle the tool, and make the tool executor.
        self.tool_handler: ToolHandler = ToolHandler()
        self.tool_executor: ToolExecutor = ToolExecutor(
            max_concurrency=self.max_concurrency,
        )

        # Handle the context. If there's no defaulot, create a deefault.
        self.context_handler: ContextHandler = context_handler or ContextHandlerLinear(
            compacting_llmfetcher_handler=self.llm_fetcher,
            max_context_threshold=self.max_context_threshold,
        )
        self.context_handler.tool_result_context_limit = tool_result_context_limit
        configured_linear = self.context_handler.linear
        configured_linear.tool_result_context_limit = tool_result_context_limit
        binder=getattr(self.context_handler,'bind_checkpoint',None)
        if binder is not None:binder(self.context_path)

        # The Agent is the sole Composer owner. Every source other than the
        # handler is supplied explicitly by the host; no source is inherited
        # from a ContextHandler-owned registry.
        self.context_composer = ContextComposer(
            (self.context_handler,),
            priority_overrides=context_block_order,
        )
        for provider in context_providers:
            self.context_composer.register(provider)

        if context_handler is not None:
            configured_linear = context_handler.linear
            self.max_context_threshold = configured_linear.compress_threshold

        # Route compaction lifecycle events from the inner linear handler into
        # this Agent's event stream (source="context"), so they persist into
        # events.ndjson and reach the SSE stream. Custom handlers (e.g. the
        # retrieval wrapper) expose the linear handler through ``.linear``.
        linear = self.context_handler.linear
        linear.set_compaction_event_hook(self._compaction_event_hook)

        # This attribute will be assigned by ExecutionGraph so Agent-level events retain their node.
        self._agent_name_in_graph: str = ""

        # Cumulative token usage across all rounds of the most recent run.
        self.usage: TokenUsage = TokenUsage()
        # Cumulative token usage across every run this Agent has executed.
        # Unlike ``usage`` it is never reset when a new lifecycle starts, so
        # the Session aggregate preserves earlier lifecycles instead of
        # dropping back to the newest run's totals.
        self.lifetime_usage: TokenUsage = TokenUsage()

        # hook system
        self.hooks: list[ExecutionHook] = []

        # Terminal workflow tools request this event after persisting their
        # result. ``run`` observes it only at a complete step boundary.
        self._completion_requested = threading.Event()
        self._stop_turn_requested = threading.Event()
        self._stop_turn_reason = ""
        self._termination_lock = threading.Lock()
        self.last_outcome: AgentRunOutcome | None = None
        # Incomplete-round termination bookkeeping.  Identities are scoped to
        # one invocation_id + round so duplicate reporters produce one fact.
        self._terminated_rounds: set[tuple[str, int]] = set()
        self._pending_resume_hint: dict[str, Any] | None = None
        self._round_partial: dict[str, Any] = {}
        # Bounded automatic recovery for a failed model round.  The retry
        # budget comes from the configured backend ``max_retries`` so a host
        # that disables retries keeps one-attempt behavior.
        self._model_recovery_backoff_seconds = 1.0

        if enable_stop_turn:
            # This reserved tool is a control signal, not a business
            # capability. It travels through the native tool channel and
            # never enters system text.
            self.add_stop_turn_tool()

    # -- hooks ----------------------------------------------------------

    def add_hook(self, hook: ExecutionHook) -> None:
        """Register an execution-event receiver.

        Args:
            hook: Callback invoked synchronously for each agent event.

        Returns:
            None.
        """
        self.hooks.append(hook)

    def remove_hook(self, hook: ExecutionHook) -> bool:
        """Unregister one execution-event receiver.

        Args:
            hook: Previously registered callback.

        Returns:
            ``True`` when the callback was removed, otherwise ``False``.
        """
        try:
            self.hooks.remove(hook)
        except ValueError:
            return False
        return True

    def request_completion(self) -> None:
        """Request completion after the active model-and-tool step finishes.

        Terminal workflow tools, such as a dispatched worker's
        ``report_task``, call this method after writing their durable result.
        The request never interrupts model inference or a parallel tool batch;
        ``run`` observes it only after that complete step is stored.

        Returns:
            None.
        """
        self._completion_requested.set()

    def request_turn_stop(self, reason: str = "") -> None:
        """Request a normal boundary from the reserved ``stop_turn`` tool.

        Args:
            reason: Optional model-provided explanation retained in the
                outcome and lifecycle event, not as a final user answer.

        Side Effects:
            Marks the current model-and-tool batch terminal. The Agent waits
            for every concurrently requested tool to finish first.
        """
        with self._termination_lock:
            self._stop_turn_reason = reason.strip()
        self._stop_turn_requested.set()

    def add_stop_turn_tool(self) -> bool:
        """Register the reserved model-visible control tool for ending a turn.

        Returns:
            ``True`` when ``stop_turn`` was newly registered. ``False`` means
            this Agent already has a tool with that reserved name.
        """
        return self.add_tool(self._create_stop_turn_tool())

    def _create_stop_turn_tool(self) -> Tool:
        """Create the reserved model-visible control tool for ending a turn.

        Returns:
            A native ``stop_turn`` tool. Its handler records a request and
            :meth:`run` applies the result at the completed batch boundary.
        """
        def stop_turn(reason: str = "") -> str:
            """Record a requested turn stop without interrupting sibling tools."""
            self.request_turn_stop(reason)
            return "Turn completion requested."

        return Tool(
            name="stop_turn",
            description=(
                "End the current Agent turn after this complete tool batch. "
                "Use only when no final user-facing answer should be emitted."
            ),
            schemas=ToolSchema(properties=[
                ToolParameter(
                    name="reason",
                    required=False,
                    description="Optional concise reason for ending this turn.",
                ),
            ]),
            handler=stop_turn,
        )

    @staticmethod
    def _control_force_stopped(control: AgentRunControl | None) -> bool:
        """Return whether a control exposes an active force-stop event."""
        event = getattr(control, "force_stopped", None)
        try:
            return bool(event is not None and event.is_set())
        except Exception:
            return False

    @staticmethod
    def _control_stop_requested(control: AgentRunControl | None) -> bool:
        """Return whether a control has any stop request."""
        if control is None:
            return False
        try:
            return bool(control.should_stop())
        except Exception:
            return False

    def _model_recovery_limit(self) -> int:
        """Return how many automatic retries a failed model round may use.

        The host already configures ``max_retries`` on each backend.  Reusing
        that value keeps one user-facing retry budget instead of introducing
        a second setting that can silently disagree with provider retries.
        """
        configs: list[object] = []
        backends = getattr(self.llm_fetcher, "backends", None)
        if isinstance(backends, Mapping):
            configs.extend(backends.values())
        if not configs:
            default = getattr(self.llm_fetcher, "default_backend_config", None)
            if default is not None:
                configs.append(default)
        limit = 0
        for config in configs:
            try:
                limit = max(limit, int(getattr(config, "max_retries", 0) or 0))
            except (TypeError, ValueError):
                continue
        return max(0, limit)

    @staticmethod
    def _is_recoverable_model_error(error: BaseException) -> bool:
        """Return whether a model dispatch failure may be retried safely.

        Provider/transport failures are transient candidates.  Cancellation,
        trace persistence failures and programming errors are not retried:
        repeating them would either violate a stop request or duplicate a
        failure that is already known to be non-transient.
        """
        if isinstance(error, LLMRequestCancelled):
            return False
        return isinstance(error, (LLMError, TimeoutError, ConnectionError, OSError))

    def _wait_before_model_recovery(
        self,
        retry_index: int,
        control: AgentRunControl | None,
    ) -> None:
        """Wait with cancellation-aware exponential backoff before retrying."""
        base = max(0.0, float(self._model_recovery_backoff_seconds))
        delay = min(8.0, base * (2 ** max(0, retry_index)))
        if delay <= 0:
            return
        deadline = time.monotonic() + delay
        while True:
            if self._control_stop_requested(control):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))

    @staticmethod
    def _error_payload(error: object) -> dict[str, str] | None:
        """Normalize an exception/error mapping into bounded JSON fields."""
        if error is None:
            return None
        if isinstance(error, Mapping):
            kind = str(error.get("type") or "Error")
            message = str(error.get("message") or error.get("detail") or "")
        elif isinstance(error, BaseException):
            kind = type(error).__name__
            message = str(error)
        else:
            kind = "Error"
            message = str(error)
        return {"type": kind[:120], "message": message[:4000]}

    @staticmethod
    def _serialize_tool_result(raw: object) -> object:
        """Project one tool result into the same shape as tools_completed."""
        if isinstance(raw, ImageToolResult):
            return {"text": raw.text, "images": raw.images}
        if isinstance(raw, Exception):
            return {"error": {"type": type(raw).__name__, "message": str(raw)[:4000]}}
        return raw

    @staticmethod
    def _partial_values(partial: Mapping[str, Any] | None) -> tuple[str, str, str]:
        """Return text/reasoning/tool-argument text from a partial state dict."""
        def text_of(value: object) -> str:
            if isinstance(value, list):
                return "".join(str(item) for item in value)
            return str(value or "")
        if not isinstance(partial, Mapping):
            return "", "", ""
        return (
            text_of(partial.get("content")),
            text_of(partial.get("reasoning")),
            text_of(partial.get("tool_arguments")),
        )

    def _terminate_uncommitted_round(
        self,
        round_idx: int,
        *,
        phase: str,
        outcome: str,
        error: object = None,
        reason: str = "",
        stop_requested: bool = False,
        force_stopped: bool = False,
        partial: Mapping[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        save_error: object = None,
        committed: bool = False,
    ) -> None:
        """Persist and emit one idempotent ``agent:round_terminated`` fact.

        Content/tool results received before termination are retained in the
        event and in the pending continuation descriptor, while uncommitted
        transcript rows are discarded so the model context keeps only its last
        complete commit.
        """
        identity = getattr(self, "_trace_identity", {}) or {}
        invocation_id = str(identity.get("invocation_id") or "")
        key = (invocation_id, round_idx)
        if key in self._terminated_rounds:
            return
        self._terminated_rounds.add(key)
        content, reasoning, tool_arguments = self._partial_values(partial)
        tool_entries = list(tools or [])
        completed = [dict(t) for t in tool_entries if t.get("status") == "completed"]
        failed = [dict(t) for t in tool_entries if t.get("status") == "failed"]
        unconfirmed = [dict(t) for t in tool_entries if t.get("status") in {"unconfirmed", "running", "started"}]
        not_started = [dict(t) for t in tool_entries if t.get("status") == "not_started"]
        error_payload = self._error_payload(error)
        save_payload = self._error_payload(save_error)
        detail = reason.strip() or (error_payload or {}).get("message", "")
        info: dict[str, object] = {
            "round": round_idx,
            "phase": phase,
            "outcome": outcome,
            "reason": detail,
            "error": error_payload,
            "completed_tools": completed,
            "failed_tools": failed,
            "unconfirmed_tools": unconfirmed,
            "not_started_tools": not_started,
        }
        linear = getattr(self.context_handler, "linear", None)
        # Composed handlers may keep transient ingest buffers tied to the
        # transcript; prefer their discard hook, which also delegates to the
        # inner linear handler.
        discard = getattr(self.context_handler, "discard_uncommitted", None)
        if callable(discard):
            discard()
        elif linear is not None and hasattr(linear, "discard_uncommitted"):
            linear.discard_uncommitted()
        # A stop after a committed round never creates a resume note.  Only
        # uncommitted termination records the continuation descriptor.
        if linear is not None and hasattr(linear, "record_resume_context"):
            linear.record_resume_context(info)
        self._pending_resume_hint = info
        descriptor_error: object = save_error
        if self.context_path is not None and save_error is None:
            # The descriptor is an explicit continuation hint, persisted in
            # handler metadata while the uncommitted transcript rows stay out.
            try:
                saved = self.context_handler.save(self.context_path)
                if not saved:
                    descriptor_error = getattr(self.context_handler, "last_save_error", None) or RuntimeError(
                        "context checkpoint save returned false"
                    )
            except Exception as exc:  # a descriptor failure must stay visible
                descriptor_error = exc
        if descriptor_error is not None:
            save_payload = self._error_payload(descriptor_error)
        data: dict[str, Any] = {
            "round": round_idx,
            "round_id": f"{invocation_id}:{round_idx}",
            "phase": phase,
            "outcome": outcome,
            "reason": detail,
            "error": error_payload,
            "stop_requested": bool(stop_requested),
            "force_stopped": bool(force_stopped),
            "committed": bool(committed),
            "save_failed": bool(save_payload is not None),
            "save_error": save_payload,
            "assistant_content": content,
            "reasoning_content": reasoning,
            "tool_arguments": tool_arguments,
            "tool_calls": tool_entries,
            "context_timeline": int(
                getattr(linear, "_committed_timeline", None)
                if getattr(linear, "_committed_timeline", None) is not None
                else getattr(linear, "_round", 0) or 0
            ) if linear is not None else 0,
            "timestamp": time.time(),
        }
        self._emit(
            "agent",
            getattr(self, "_agent_name_in_graph", ""),
            "agent:round_terminated",
            f"Round {round_idx} terminated during {phase} ({outcome})",
            data=data,
        )

    @staticmethod
    def _confirmation_tools(
        requested_calls: list[dict[str, Any]],
        executions: Mapping[int, ToolExecution[Any]] | None = None,
        statuses: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Build per-tool status rows for a cancelled or committed batch."""
        entries: list[dict[str, Any]] = []
        for index, call in enumerate(requested_calls):
            entry: dict[str, Any] = {
                "call_id": call.get("call_id"),
                "stream_call_id": call.get("stream_call_id"),
                "trace_tool_id": call.get("trace_tool_id"),
                "name": call.get("name"),
                "args": call.get("args"),
                "arguments": call.get("args"),
            }
            execution = executions.get(index) if executions else None
            status = statuses[index] if statuses is not None and index < len(statuses) else None
            if execution is not None or status in {"completed", "failed"}:
                if execution is None:
                    entry["status"] = "failed"
                    entry["ok"] = False
                    continue
                raw_result = execution.result
                ok = not isinstance(raw_result, Exception)
                if isinstance(raw_result, dict) and raw_result.get("ok") is False:
                    ok = False
                entry.update({
                    "status": "completed" if ok else "failed",
                    "ok": ok,
                    "result": Agent._serialize_tool_result(raw_result),
                    "duration_ms": execution.duration_ms,
                })
            elif status in {"running", "started"}:
                entry["status"] = "unconfirmed"
            else:
                entry["status"] = "not_started"
            entries.append(entry)
        return entries

    def _set_outcome(
        self,
        termination: AgentRunTermination,
        rounds: int,
        *,
        detail: str = "",
        output: LLMOutput | None = None,
    ) -> AgentRunOutcome:
        """Record and publish the single explicit terminal result of this run.

        Args:
            termination: Classification selected at a safe Agent boundary.
            rounds: Number of model rounds completed before the boundary.
            detail: Optional concise explanation of that boundary.
            output: Last completed model response, if available.

        Returns:
            The stored outcome for in-process hosts.
        """
        outcome = AgentRunOutcome(termination, rounds, detail, output)
        self.last_outcome = outcome
        self._emit(
            "agent", self._agent_name_in_graph, "agent:termination",
            f"Terminated as {termination.value}", data=outcome.to_dict(),
        )
        return outcome

    def set_context_threshold(
        self,
        max_context_threshold: int,
        *,
        persist: bool = False,
    ) -> bool:
        """Update the compaction threshold used by this Agent's context.

        Args:
            max_context_threshold: Character count that triggers context
                compaction. It must be at least ``1024``.
            persist: Whether to immediately save the updated handler at
                ``context_path`` so a following :meth:`run` load observes the
                new value.

        Returns:
            ``True`` when the active handler exposes a mutable compression
            threshold and, when requested, saving succeeds. ``False`` means a
            custom handler does not support threshold synchronization or its
            persistence failed.

        Raises:
            ValueError: If ``max_context_threshold`` is below ``1024``.

        Side Effects:
            Updates ``self.max_context_threshold``. Graph context handlers are
            synchronized through their embedded linear handler.
        """
        if max_context_threshold < 1024:
            raise ValueError("max_context_threshold must be at least 1024")
        self.max_context_threshold = max_context_threshold
        handler = self.context_handler
        linear = handler.linear
        linear.compress_threshold = max_context_threshold
        if persist and self.context_path is not None:
            return bool(handler.save(self.context_path))
        return True

    def _emit(
        self,
        source: str,
        agent_name: str,
        event_type: str,
        message: str = "",
        data: Any = None,
    ) -> None:
        """Send one event to each registered hook, isolating hook failures.

        Args:
            source: Event source identifier.
            agent_name: Stable graph name of the emitting Agent.
            event_type: Machine-readable lifecycle event name.
            message: Human-readable event description.
            data: Optional structured event payload.

        Returns:
            None.
        """
        payload = dict(data) if isinstance(data, dict) else data
        if isinstance(payload, dict):
            payload = {**getattr(self, '_trace_identity', {}), **payload}
        event = ExecutionEvent(
            source=source,
            agent_name=agent_name,
            event_type=event_type,
            message=message,
            data=payload,
        )
        for hook in self.hooks:
            try:
                hook(event)
            except Exception as error:
                from ..events import TracePersistenceError
                if isinstance(error, TracePersistenceError): raise


    def _compaction_event_hook(
        self,
        event_type: str,
        message: str,
        data: dict,
    ) -> None:
        """Publish a context-handler compaction lifecycle event.

        Attached to the inner :class:`ContextHandlerLinear` compaction
        observer. Invoked synchronously for each compaction stage
        (started / success / failed / skipped); any observer failure is
        isolated inside the handler, so a broken stream can never break
        compaction. ``_agent_name_in_graph`` is read at call time so the
        ExecutionGraph-assigned node name is always used.
        """
        if data.get('trace_kind')=='internal':
            data={**data,'parent_trace_call_id':getattr(self,'_trace_identity',{}).get('trace_call_id')}
        if event_type == 'agent:internal_response':
            if not hasattr(self,'_trace_internal_results'):self._trace_internal_results=[]
            self._trace_internal_results.append({key:data[key] for key in ('trace_call_id','trace_attempt_id','trace_kind','purpose','compaction_id') if key in data})
        self._emit(
            "context",
            self._agent_name_in_graph,
            event_type,
            str(message),
            data=data,
        )

    @staticmethod
    def _usage_data(usage: TokenUsage) -> dict[str, int]:
        """Serialize every normalized usage dimension for durable events."""
        return {
            "input": usage.input_tokens or 0,
            "output": usage.output_tokens or 0,
            "total": usage.total_tokens or 0,
            "cached": usage.cached_tokens or 0,
            "reasoning": usage.reasoning_tokens or 0,
        }

    @staticmethod
    def _request_index(request: RemoteRequestSnapshot, round_idx: int) -> RequestIndex:
        """Build a durable, content-free index for one remote LLM request.

        The request body is intentionally never copied into the lifecycle
        event.  Operators can inspect composition, provenance identifiers,
        schema hashes, and sizing without persisting prompts or tool payloads.
        """
        messages = request.messages
        encoded = json.dumps(messages, ensure_ascii=False, sort_keys=True, default=str)
        roles: dict[str, int] = {}
        source_ids: list[str] = []
        characters = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "unknown")
            roles[role] = roles.get(role, 0) + 1
            for key in ("record_id", "sequence", "timeline"):
                value = message.get(key)
                if value is not None:
                    source_ids.append(f"{key}:{value}")
            content = message.get("content", "")
            characters += len(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str))
        tool_hashes = []
        for tool in request.tools:
            serialized = json.dumps(tool, ensure_ascii=False, sort_keys=True, default=str)
            tool_hashes.append(hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16])
        return RequestIndex(
            request_id=uuid.uuid4().hex,
            round=round_idx,
            model=request.model,
            stream=request.stream,
            message_count=len(messages),
            message_roles=roles,
            source_ids=list(dict.fromkeys(source_ids)),
            input_characters=characters,
            estimated_input_tokens=max(0, round(characters / 4)),
            input_sha256=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            tool_count=len(tool_hashes),
            tool_schema_hashes=tool_hashes,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            thinking_mode=request.thinking_mode,
            reasoning_effort=request.reasoning_effort,
        )

    # The calls ledger renders a readable per-round request preview.  A later
    # round resends the whole running context, so persisting every message
    # verbatim would grow the journal quadratically; each message is capped and
    # only the newest tail window is retained.
    _REQUEST_CONTENT_MESSAGE_LIMIT = 2000
    _REQUEST_CONTENT_CHARACTER_LIMIT = 200000

    @classmethod
    def _request_content(cls, request: RemoteRequestSnapshot, round_idx: int) -> RequestContent:
        """Build a capped, readable preview of one dispatch-ready request.

        The companion index from ``_request_index`` never carries content; this
        payload is the only request body allowed to reach the ledger, and it is
        deliberately emitted as a sibling top-level key so the console
        ``events()`` projection (which reads only ``request``) stays index-only.

        Args:
            request: Provider-prepared ``RemoteRequestSnapshot`` for one attempt.
            round_idx: One-based round the request belongs to.

        Returns:
            ``model`` plus a capped tail of ``messages`` and the count of
            earlier messages dropped from that tail.
        """
        messages = [message for message in request.messages if isinstance(message, dict)]
        kept = messages[-cls._REQUEST_CONTENT_MESSAGE_LIMIT:]
        rendered: list[dict[str, Any]] = []
        for message in kept:
            content = message.get("content", "")
            text = content if isinstance(content, str) else json.dumps(
                content, ensure_ascii=False, default=str)
            rendered.append(RequestContentMessage(
                role=str(message.get("role") or "unknown"),
                content=text[:cls._REQUEST_CONTENT_CHARACTER_LIMIT],
                characters=len(text),
                truncated=len(text) > cls._REQUEST_CONTENT_CHARACTER_LIMIT,
            ))
        return RequestContent(
            round=round_idx,
            model=request.model,
            messages=rendered,
            omitted_messages=max(0, len(messages) - len(kept)),
        )

    def _trace_request(self, name, round_idx, request):
        if self._trace_identity.get('trace_attempt_id'):
            self._emit('agent', name, 'agent:model_failed', 'Previous dispatch did not complete',
                       data={'round': round_idx, 'error': 'retry or backend fallback'})
        self._trace_identity['trace_attempt_id'] = uuid.uuid4().hex
        self._emit('agent', name, 'agent:remote_request', 'Remote request prepared',
                   data={'round': round_idx, 'request': asdict(self._request_index(request, round_idx)),
                         'request_snapshot': request.to_dict(),
                         'trace_backend': {'name': request.backend_name or self.llm_fetcher.default_backend_config.name,
                                           'provider': request.provider or self.llm_fetcher.default_backend_config.provider,
                                           'model': request.model}})

    def _trace_tool(self, key):
        return self._trace_tools.setdefault(key, uuid.uuid4().hex)

    def _drain_internal_usage(self, name: str) -> None:
        """Publish and aggregate each hidden LLM call once, if supported."""
        for record in self.context_handler.drain_usage_records():
            if not isinstance(record, UsageRecord):
                continue
            add_usage(self.usage, record.usage)
            add_usage(self.lifetime_usage, record.usage)
            identities = (self._trace_internal_results.pop(0) if record.kind == 'compaction' and getattr(self,'_trace_internal_results',[]) else {
                'trace_call_id':uuid.uuid4().hex,'trace_attempt_id':uuid.uuid4().hex,
                'trace_kind':'internal','purpose':record.kind})
            self._emit(
                "agent", name, "agent:internal_usage",
                f"Internal {record.kind} LLM call",
                data={**identities, "kind": record.kind, "usage": self._usage_data(record.usage)},
            )

    # -- tool registration ----------------------------------------------

    def add_tool(self, tool: Tool) -> bool:
        """Register one callable tool on this Agent.

        Args:
            tool: Tool schema and handler exposed to the model.

        Returns:
            ``True`` when registration succeeds, otherwise ``False``.
        """
        return self.tool_handler.add_tool(tool=tool)

    def add_tools(self, tools: List[Tool]) -> bool:
        """Register a batch of tools in the supplied order.

        Args:
            tools: Tool definitions to register.

        Returns:
            ``True`` only when every registration succeeds.
        """
        results: List[bool] = [False for _ in range(len(tools))]
        for idx, tool in enumerate(tools):
            results[idx] = self.add_tool(tool=tool)

        out = True
        for r in results:
            out *= r
        return bool(out)

    # -- internal --------------------------------------------------------

    def _build_prompt(self) -> str:
        """Return the system prompt without serializing registered tools into it.

        Tool definitions travel only through ``LLMFetcher.fetch(..., tools=)``.
        The provider handler converts that collection to its native wire schema.
        Keeping the textual ``Tool.__str__`` fallback out of this message avoids
        sending the same schemas both in ``messages`` and in the provider's
        top-level ``tools`` field.

        Returns:
            Exact system-role instruction text for the next model request.
        """
        return self.system_prompt

    def _save_context(self) -> bool:
        """Persist the current context when this Agent has a storage path.

        Returns:
            ``True`` when persistence is disabled or the configured context
            was saved successfully.

        Raises:
            ContextSaveError: If the configured handler rejects the commit.

        This helper is called for both ordinary completion and cooperative
        stops so a completed model-and-tool boundary is never lost merely
        because execution will not enter another round.
        """
        if self.context_path is None:
            return True
        if not self.context_handler.save(self.context_path):
            cause = self.context_handler.last_save_error
            detail = (
                f" ({type(cause).__name__}: {str(cause)[:500]})"
                if isinstance(cause, Exception)
                else ""
            )
            error = ContextSaveError(
                f"Could not save context checkpoint: {self.context_path}{detail}"
            )
            if isinstance(cause, Exception):
                raise error from cause
            raise error
        return True

    def compact_context(self, *, control: AgentRunControl | None = None) -> bool:
        """Run the same cancellable compactor used by automatic compaction.

        Hosts use this entry point for an explicit user request. The context
        handler remains the owner of summary parsing and durable state, so an
        explicit compaction cannot drift from automatic behavior.
        """
        controller = control if _supports_force_control(control) else None
        compacted = bool(self.context_handler.compact(controller=controller))
        if compacted:
            self._save_context()
        return compacted

    def _apply_steers(self, steers: list[Any]) -> list[str]:
        """Append drained steering inputs to context, preserving image references."""
        messages: list[str] = []
        for steer in steers:
            text = str(steer)
            messages.append(text)
            steer_images = getattr(steer, "images", None) or ()
            if steer_images:
                self.context_handler.add_user_message(
                    message=UserMessage(text, list(steer_images))
                )
            else:
                self.context_handler.add_user_message(message=text)
        return messages

    def _compact_for_image_budget(self, *, control: AgentRunControl | None = None) -> bool:
        """Compact before the next request reaches the image-count guard.

        Keep the newest image-bearing message visible after compaction. This
        matters for screenshots: the model has not yet seen the latest tool
        result when the request budget is reached.
        """
        messages = self.context_handler.build_messages()
        count = sum(len(message.images) for message in messages)
        if count < MAX_REQUEST_IMAGES:
            return False
        recent_images = next(
            (message.images for message in reversed(messages) if message.images),
            [],
        )[-8:]
        if not self.compact_context(control=control):
            linear = self.context_handler.linear
            reason = linear.last_compaction_error or "unknown error"
            raise RuntimeError(f"Image budget compaction failed: {reason}")
        if recent_images:
            self.context_handler.add_user_message(UserMessage(
                "Most recent image retained after context compaction.", recent_images,
            ))
            self._save_context()
        return True

    def _fetch_model_with_force_stop(
        self,
        *,
        control: AgentRunControl | None = None,
        **fetch_kwargs: Any,
    ) -> LLMOutput:
        """Fetch one model response, allowing a terminal browser force-stop.

        Args:
            control: Optional cooperative controller.  A controller may also
                expose a ``force_stopped`` ``threading.Event`` for immediate
                cancellation; that optional extension is intentionally not
                required for library-only controllers.
            **fetch_kwargs: Keyword arguments forwarded unchanged to
                ``LLMFetcher.fetch``.

        Returns:
            The completed normalized model response.

        Raises:
            AgentRunStopped: If ``force_stopped`` is set before the provider
                call completes.  No incomplete model response is persisted.
            Exception: Any provider exception raised by ``LLMFetcher.fetch``.

        Side Effects:
            Uses a daemon worker while a force-stop event is available.  On a
            force-stop it asks the fetcher to close provider transports before
            ending the Agent thread; the worker cannot mutate Agent context.
        """
        controller = control if _supports_force_control(control) else None
        return self.llm_fetcher.fetch(controller=controller, **fetch_kwargs)

    def _stream_model_response(
        self,
        *,
        name: str,
        round_idx: int,
        control: AgentRunControl | None = None,
        **fetch_kwargs: Any,
    ) -> LLMOutput:
        """Stream one provider response, emit deltas, and rebuild its final form.

        Args:
            name: Stable emitting Agent identity.
            round_idx: Current model round for SSE correlation.
            control: Optional control whose force-stop event is checked between
                received chunks.
            **fetch_kwargs: Arguments forwarded to ``LLMFetcher.fetch_stream``.

        Returns:
            A complete backend-neutral output suitable for the normal tool and
            context pipeline.
        """
        partial = getattr(self, "_round_partial", None)
        if not isinstance(partial, dict):
            partial = {}
            self._round_partial = partial
        content = partial.get("content")
        if not isinstance(content, list):
            content = []
            partial["content"] = content
        reasoning = partial.get("reasoning")
        if not isinstance(reasoning, list):
            reasoning = []
            partial["reasoning"] = reasoning
        tool_arguments = partial.get("tool_arguments")
        if not isinstance(tool_arguments, list):
            if isinstance(tool_arguments, str) and tool_arguments:
                tool_arguments = [tool_arguments]
            else:
                tool_arguments = []
            partial["tool_arguments"] = tool_arguments
        calls: list[LLMToolCall] = []
        channel = "content"
        tool_payload: list[str] = []
        tool_stream_index = 0
        tool_stream_call_id: str | None = None
        controller = control if _supports_force_control(control) else None
        backend = self.llm_fetcher.default_backend_config
        # The fetcher fills this per-call accumulator with the provider's
        # streamed usage so streamed rounds carry the same token accounting
        # as non-streamed rounds (agent:usage ledger, round_usage, totals).
        stream_usage = TokenUsage()

        for chunk in self.llm_fetcher.fetch_stream(
            controller=controller, usage_sink=stream_usage, **fetch_kwargs
        ):
            if chunk == "\n<think>\n":
                channel = "reasoning"
                continue
            if chunk == "\n</think>\n":
                channel = "content"
                continue
            if chunk == "\n<tool_call>\n":
                channel = "tool_call"
                tool_payload = []
                tool_stream_call_id = f"stream_{round_idx}_{tool_stream_index}"
                tool_stream_index += 1
                self._emit(
                    "agent", name, "agent:tool_call_started", "Streaming tool call",
                    data={"round": round_idx, "call_id": tool_stream_call_id, "trace_tool_id": self._trace_tool(tool_stream_call_id)},
                )
                continue
            if chunk == "\n</tool_call>\n":
                channel = "content"
                try:
                    payload = json.loads("".join(tool_payload))
                except json.JSONDecodeError:
                    payload = {}
                if isinstance(payload, dict) and isinstance(payload.get("name"), str):
                    arguments = payload.get("arguments", {})
                    call = LLMToolCall(
                        # Handlers stream the provider wire spelling; this is
                        # the single place a streamed tool name is decoded, so
                        # no handler may decode a stream payload itself.
                        name=decode_tool_name(payload["name"]),
                        arguments=arguments if isinstance(arguments, dict) else {},
                        call_id=str(payload["call_id"]) if payload.get("call_id") else None,
                    )
                    calls.append(call)
                    trace_tool_id = self._trace_tool(tool_stream_call_id)
                    if call.call_id: self._trace_tools[call.call_id] = trace_tool_id
                    self._emit(
                        "agent", name, "agent:tool_call_ready", "Tool call arguments ready",
                        data={
                            "round": round_idx,
                            "call_id": call.call_id or tool_stream_call_id,
                            "stream_call_id": tool_stream_call_id,
                            "trace_tool_id": trace_tool_id,
                            "name": call.name,
                            "args": call.arguments,
                            "arguments": call.arguments,
                        },
                    )
                tool_stream_call_id = None
                continue
            if channel == "tool_call":
                partial["phase"] = "tool_arguments"
                tool_payload.append(chunk)
                tool_arguments.append(chunk)
                self._emit(
                    "agent", name, "agent:stream_delta", "Streamed tool arguments",
                    data={
                        "round": round_idx,
                        "channel": "tool_arguments",
                        "call_id": tool_stream_call_id,
                        "delta": chunk,
                        "trace_tool_id": self._trace_tool(tool_stream_call_id),
                    },
                )
                continue
            partial["phase"] = "model_generation"
            target = reasoning if channel == "reasoning" else content
            target.append(chunk)
            self._emit(
                "agent", name, "agent:stream_delta", "Streamed model delta",
                data={"round": round_idx, "channel": channel, "delta": chunk},
            )

        return LLMOutput(
            content="".join(content),
            provider=backend.provider,
            backend_name=backend.name,
            model=backend.model,
            reasoning_content="".join(reasoning),
            tool_calls=calls,
            usage=stream_usage,
        )

    # -- run ------------------------------------------------------------

    @_trace_invocation
    def run(
        self,
        message: str,
        max_rounds: int | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        verbose: bool = False,
        control: AgentRunControl | None = None,
        stream: bool | None = None,
        thinking_mode: str | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMOutput:
        """Run the Agent until one explicit terminal outcome is reached.

        Args:
            message: User request or explicit task package for this run.
            max_rounds: Maximum model-and-tool steps. ``None`` uses the
                Agent's ``default_max_rounds``; ``0`` means unlimited.
            temperature: Model sampling temperature. ``None`` uses the
                Agent's configured ``default_temperature``.
            max_tokens: Maximum generated tokens per model step. ``None``
                uses the Agent's ``default_max_tokens``.
            verbose: Whether to print per-round diagnostic output.
            control: Optional cooperative stop and steering source. It is read
                after each completed model-and-tool step, never mid-step.
            stream: Whether to emit provider text/thinking deltas. ``None``
                uses ``default_stream``.

        Returns:
            Last model output produced by the Agent.

        Raises:
            ValueError: If a resolved execution budget is negative or the
                token budget is not positive.
            AgentRunStopped: If ``control`` requests a stop after a completed
                model-and-tool boundary. That boundary is persisted before
                the exception is raised.
            AgentRunLimitReached: If the last permitted response still
                requests tools and therefore cannot be a final answer.
            RuntimeError: If a model returns neither tool calls nor formal
                answer content; this is an invalid empty response rather than
                a successful completion.
            ContextLoadError: If an existing checkpoint cannot be restored.
            ContextSaveError: If a completed boundary cannot be persisted.
        """
        resolved_max_rounds = self.default_max_rounds if max_rounds is None else max_rounds
        resolved_max_tokens = (
            self.default_max_tokens if max_tokens is None else max_tokens
        )
        resolved_temperature = self.default_temperature if temperature is None else temperature
        resolved_stream = self.default_stream if stream is None else stream
        resolved_thinking_mode = self.thinking_mode if thinking_mode is None else thinking_mode
        resolved_reasoning_effort = self.reasoning_effort if reasoning_effort is None else reasoning_effort
        if resolved_thinking_mode not in {"auto", "on", "off"}:
            raise ValueError("thinking_mode must be auto, on, or off")
        if resolved_reasoning_effort not in {"auto", "low", "medium", "high"}:
            raise ValueError("reasoning_effort must be auto, low, medium, or high")
        if resolved_max_rounds < 0:
            raise ValueError("max_rounds must be zero or greater")
        if resolved_max_tokens <= 0:
            raise ValueError("max_tokens must be greater than zero")
        if isinstance(resolved_temperature, bool) or not isinstance(resolved_temperature, (int, float)) or not 0 <= resolved_temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")
        self._completion_requested.clear()
        self._stop_turn_requested.clear()
        with self._termination_lock:
            self._stop_turn_reason = ""
        self.last_outcome = None
        name = self._agent_name_in_graph

        self._trace_identity = {'invocation_id': uuid.uuid4().hex}
        self._terminated_rounds = set()
        self._trace_tools = {}
        self._trace_internal_results = []
        backend: LLMBackendConfig = self.llm_fetcher.default_backend_config
        self._emit(
            "agent",
            name,
            "agent:start",
            str(message),
            data={
                "backend": {
                    "name": backend.name,
                    "provider": backend.provider,
                    "model": backend.model,
                },
                "tools": [
                    {"name": tool.name, "description": tool.description}
                    for tool in self.tool_handler.get_all_tools()
                ],
            },
        )

        prompt: str = self._build_prompt()  # Build system prompt.
        have_tool_call: bool = False

        desired_context_threshold: int = self.max_context_threshold
        context_file = Path(self.context_path) if self.context_path is not None else None   # if context file exists.
        load_result = False
        if context_file is not None and (context_file.exists() or context_file.with_suffix(context_file.suffix+".sqlite3").exists()):
            load_result = self.context_handler.load(context_file)
            if not load_result:
                raise ContextLoadError(f"Could not load context checkpoint: {context_file}")
        # The run configuration is authoritative for this turn. Apply it
        # after loading so a prior checkpoint cannot overwrite the UI choice.
        loaded_linear = self.context_handler.linear
        loaded_linear.compress_threshold = desired_context_threshold
        # Explicit continuation consumes a pending termination descriptor into
        # a concise derived note.  The note is persisted in handler metadata
        # and never becomes a durable transcript turn.
        activate = getattr(loaded_linear, "begin_explicit_run", None) or getattr(loaded_linear, "activate_resume_note", None)
        activated = activate() if callable(activate) else None
        if not activated and self._pending_resume_hint:
            if hasattr(loaded_linear, "record_resume_context"):
                loaded_linear.record_resume_context(self._pending_resume_hint)
                activate = getattr(loaded_linear, "begin_explicit_run", None) or getattr(loaded_linear, "activate_resume_note", None)
                if callable(activate):
                    activate()
        self._pending_resume_hint = None
        if verbose:
            if not load_result:
                print(
                    "Context not loaded, check for whether file not exist "
                    "or else issues."
                )
            else:
                print("Context loaded: ", self.context_path)

        self.context_handler.add_user_message(message=message)
        self.usage = TokenUsage()
        self._drain_internal_usage(name)

        result: Optional[LLMOutput] = None
        round_idx = 0

        # AGent loop begins here.
        while resolved_max_rounds == 0 or round_idx < resolved_max_rounds:
            round_idx += 1
            if verbose:
                print("=" * 10 + "  ROUND " + str(round_idx) + "=" * 10)

            # Screenshots and reopened images accumulate in durable context.
            # Compact while there is still room for the newest image to be
            # carried into the next request instead of failing at dispatch.
            self._compact_for_image_budget(control=control)
            self._drain_internal_usage(name)

            self._trace_identity = {'invocation_id': self._trace_identity['invocation_id'],
                                    'trace_call_id': uuid.uuid4().hex}
            self._trace_tools = {}
            round_started_at = time.perf_counter()
            message_input: str = ""
            if round_idx == 0:
                message_input = message

            self._emit(
                "agent",
                name,
                "agent:llm_request",
                f"LLM request round {round_idx}",
                data={
                    "round": round_idx,
                    # The journal hook overwrites ``message`` with the event
                    # description, so keep the real user text under its own key.
                    "message": str(message),
                    "user_message": str(message),
                    **({'images': message.images} if isinstance(message, UserMessage) else {}),
                    "msg": message_input,
                    "system_prompt": prompt,
                    "temperature": resolved_temperature,
                    "max_tokens": resolved_max_tokens,
                    "thinking_mode": resolved_thinking_mode,
                    "reasoning_effort": resolved_reasoning_effort,
                    "backend": {
                        "name": backend.name,
                        "provider": backend.provider,
                        "model": backend.model,
                    },
                    "tools": [
                        {"name": tool.name, "description": tool.description}
                        for tool in self.tool_handler.get_all_tools()
                    ],
                },
            )

            recovery_attempt = 0
            recovery_limit = self._model_recovery_limit()
            while True:
                self._round_partial = {
                    "content": [],
                    "reasoning": [],
                    "tool_arguments": [],
                    "phase": "model_generation",
                }
                try:
                    fetch_kwargs = dict(
                        msg=message_input,
                        system_prompt=prompt,
                        temperature=resolved_temperature,
                        context_handler=self.context_handler,
                        context_composer=self.context_composer,
                        max_tokens=resolved_max_tokens,
                        output_reasoning=self.output_reasoning,
                        thinking_mode=resolved_thinking_mode,
                        reasoning_effort=resolved_reasoning_effort,
                        tools=self.tool_handler.get_all_tools(),
                        on_request=lambda request: self._trace_request(name, round_idx, request),
                        on_retry=lambda retry_index: self._emit(
                            "agent", name, "agent:retry",
                            f"Retrying LLM request for round {round_idx} "
                            f"(retry {retry_index + 1})",
                            data={
                                "round": round_idx,
                                "retry_index": retry_index,
                                "attempt": retry_index + 1,
                            },
                        ),
                    )
                    model_started_at = time.perf_counter()
                    result = (
                        self._stream_model_response(
                            name=name, round_idx=round_idx, control=control, **fetch_kwargs
                        )
                        if resolved_stream
                        else self._fetch_model_with_force_stop(control=control, **fetch_kwargs)
                    )
                    model_duration_ms = round((time.perf_counter() - model_started_at) * 1000)
                    break
                except (AgentRunStopped, LLMRequestCancelled) as exc:
                    self._emit('agent', name, 'agent:model_failed', 'Model dispatch cancelled',
                               data={'round':round_idx,'cancelled':True,'error':{'type':type(exc).__name__,'message':str(exc)}})
                    self._terminate_uncommitted_round(
                        round_idx,
                        phase=str(self._round_partial.get("phase") or "model_generation"),
                        outcome="stopped",
                        error=exc,
                        reason=str(exc),
                        stop_requested=True,
                        force_stopped=self._control_force_stopped(control),
                        partial=self._round_partial,
                    )
                    self._set_outcome(AgentRunTermination.USER_STOPPED, round_idx)
                    if isinstance(exc, AgentRunStopped):
                        raise
                    raise AgentRunStopped(str(exc)) from exc
                except Exception as exc:
                    self._emit('agent', name, 'agent:model_failed', 'Model dispatch failed',
                               data={'round': round_idx, 'error': {'type': type(exc).__name__, 'message': str(exc)}})
                    can_recover = (
                        recovery_attempt < recovery_limit
                        and not self._control_stop_requested(control)
                        and self._is_recoverable_model_error(exc)
                    )
                    if not can_recover:
                        self._terminate_uncommitted_round(
                            round_idx,
                            phase=str(self._round_partial.get("phase") or "model_generation"),
                            outcome="failed",
                            error=exc,
                            reason=str(exc),
                            stop_requested=self._control_stop_requested(control),
                            force_stopped=self._control_force_stopped(control),
                            partial=self._round_partial,
                        )
                        raise
                    recovery_attempt += 1
                    self._emit(
                        "agent", name, "agent:retry",
                        f"Recovering LLM round {round_idx} after model failure "
                        f"(retry {recovery_attempt})",
                        data={
                            "round": round_idx,
                            "retry_index": recovery_attempt - 1,
                            "attempt": recovery_attempt,
                            "scope": "round",
                            "recovery": True,
                            "error": self._error_payload(exc),
                        },
                    )
                    self._wait_before_model_recovery(recovery_attempt - 1, control)
                    if self._control_stop_requested(control):
                        self._terminate_uncommitted_round(
                            round_idx,
                            phase=str(self._round_partial.get("phase") or "model_generation"),
                            outcome="stopped",
                            error=exc,
                            reason=str(exc),
                            stop_requested=True,
                            force_stopped=self._control_force_stopped(control),
                            partial=self._round_partial,
                        )
                        self._set_outcome(AgentRunTermination.USER_STOPPED, round_idx)
                        raise AgentRunStopped(str(exc)) from exc
                    # Start a fresh dispatch attempt within the same logical
                    # round.  The uncommitted user message stays in memory so
                    # the retry sees the same request; only the failed
                    # attempt's partial output and trace tool identities are
                    # discarded.
                    self._trace_identity.pop('trace_attempt_id', None)
                    self._trace_tools = {}

            self._round_partial["content"] = [result.content]
            self._round_partial["reasoning"] = [result.reasoning_content or ""]
            self._round_partial["phase"] = "model_response"
            if not self._trace_identity.get('trace_attempt_id'):
                self._trace_identity['trace_attempt_id'] = uuid.uuid4().hex
            trace_calls = []
            for index, tool_call in enumerate(result.tool_calls):
                key = tool_call.call_id or f'stream_{round_idx}_{index}'
                trace_calls.append({'trace_tool_id': self._trace_tool(key), 'call_id': tool_call.call_id,
                                    'name': tool_call.name, 'args': tool_call.arguments})
            self._emit('agent', name, 'agent:model_response', 'Model dispatch completed', data={
                'round': round_idx, 'assistant_content': result.content,
                'reasoning_content': result.reasoning_content or '',
                'tool_calls': trace_calls, 'usage': self._usage_data(result.usage),
                'duration_ms': model_duration_ms, 'trace_backend':{'provider':result.provider,'name':result.backend_name,'model':result.model}})

            # Accumulate token usage across rounds and across the Agent's
            # lifetime; the lifetime total is never reset at the start of a
            # run, so a new lifecycle cannot erase earlier accounting.
            step_usage = copy_usage(result.usage)
            add_usage(self.usage, step_usage)
            add_usage(self.lifetime_usage, step_usage)
            # ``agent:round`` remains the lifecycle/transcript event.  This
            # separate record is the canonical per-call usage ledger entry,
            # so consumers need not infer hidden calls from round payloads.
            self._emit(
                "agent", 
                name, 
                "agent:usage",
                f"Primary LLM usage for round {round_idx}",
                data={
                    "kind": "primary",
                    "round": round_idx,
                    "duration_ms": model_duration_ms,
                    "usage": self._usage_data(copy_usage(result.usage)),
                },
            )

            if verbose:
                print(str(result))
                print("")
                print("Tool calls: ", result.tool_calls)
                print("Tool calls nums: ", len(result.tool_calls))

            completed_calls: list[dict[str, Any]] = []
            # parse for tool call. batch execution.
            if result.tool_calls:
                requested_calls = [
                    {
                        "call_id": tool_call.call_id or f"call_{index}",
                        "stream_call_id": f"stream_{round_idx}_{index}",
                        "trace_tool_id": self._trace_tool(tool_call.call_id or f"stream_{round_idx}_{index}"),
                        "name": tool_call.name,
                        "args": tool_call.arguments,
                    }
                    for index, tool_call in enumerate(result.tool_calls)
                ]
                self._emit(
                    "agent",
                    name,
                    "agent:tools_requested",
                    f"Requested {len(requested_calls)} tool call(s)",
                    data={"round": round_idx, "tool_calls": requested_calls},
                )

                handlers, arguments = (
                    self.tool_handler.get_handlers_and_arguments(
                        list(result.tool_calls),
                    )
                )
                self._round_partial["phase"] = "tool_execution"
                tool_started_at = time.perf_counter()
                # Force-stop before any handler starts: no tool has started,
                # so every requested call is provably not_started.  Do not
                # claim start events for calls that will never execute.
                if _supports_force_control(control) and self._control_force_stopped(control):
                    statuses = ["not_started"] * len(requested_calls)
                    exc = ToolBatchCancelled(
                        "Tool batch cancelled before execution by force-stop",
                        statuses=statuses,
                    )
                    tool_entries = self._confirmation_tools(requested_calls, None, statuses)
                    self._terminate_uncommitted_round(
                        round_idx,
                        phase="tool_execution",
                        outcome="stopped",
                        error=exc,
                        reason=str(exc),
                        stop_requested=True,
                        force_stopped=True,
                        partial=self._round_partial,
                        tools=tool_entries,
                    )
                    self._set_outcome(AgentRunTermination.USER_STOPPED, round_idx)
                    self._emit(
                        "agent", name, "agent:stopped",
                        "Force-stopped before tool execution",
                        data={**self.last_outcome.to_dict(), "round": round_idx,
                              "phase": "tool_execution", "committed": False,
                              "stop_requested": True, "force_stopped": True},
                    )
                    raise AgentRunStopped(str(exc), last_output=result) from exc
                for call in requested_calls:
                    self._emit(
                        "agent", name, "agent:tool_started", "Tool execution started",
                        data={
                            "round": round_idx,
                            "call_id": call["call_id"],
                            "stream_call_id": call.get("stream_call_id"),
                            "name": call["name"],
                            "trace_tool_id": call["trace_tool_id"],
                            "started_at": time.time(),
                        },
                    )
                try:
                    executions = self.tool_executor.execute_batch_timed(
                        handlers,
                        arguments,
                        controller=(
                            control if _supports_force_control(control) else None
                        ),
                    )
                except ToolBatchCancelled as exc:
                    tool_entries = self._confirmation_tools(
                        requested_calls,
                        exc.executions,
                        exc.statuses,
                    )
                    self._terminate_uncommitted_round(
                        round_idx,
                        phase="tool_execution",
                        outcome="stopped",
                        error=exc,
                        reason=str(exc),
                        stop_requested=True,
                        force_stopped=True,
                        partial=self._round_partial,
                        tools=tool_entries,
                    )
                    self._set_outcome(AgentRunTermination.USER_STOPPED, round_idx)
                    self._emit(
                        "agent", name, "agent:stopped",
                        "Force-stopped during tool execution",
                        data={**self.last_outcome.to_dict(), "round": round_idx,
                              "phase": "tool_execution", "committed": False,
                              "stop_requested": True, "force_stopped": True},
                    )
                    raise AgentRunStopped(str(exc), last_output=result) from exc
                executed_calls: List[tuple[LLMToolCall, ToolExecution[Any]]] = list(
                    zip(result.tool_calls, executions)
                )
                have_tool_call = True

                # Preserve typed outcomes for event consumers while the model
                # receives the string map above on its next round.  Each entry
                # also carries that tool's own wall-clock duration so the chat
                # can show per-tool timing without inferring it from the batch.
                completed_calls = []
                for call, execution in zip(requested_calls, executions):
                    raw_result = execution.result
                    result_ok = not isinstance(raw_result, Exception)
                    if isinstance(raw_result, dict) and raw_result.get("ok") is False:
                        result_ok = False
                    completed_calls.append({
                        **call,
                        "ok": result_ok,
                        "result": ({'text': raw_result.text, 'images': raw_result.images}
                                   if isinstance(raw_result, ImageToolResult) else {'error':{'type':type(raw_result).__name__,'message':str(raw_result)}} if isinstance(raw_result,Exception) else raw_result),
                        "duration_ms": execution.duration_ms,
                    })
                self._emit(
                    "agent",
                    name,
                    "agent:tools_completed",
                    f"Completed {len(completed_calls)} tool call(s)",
                    data={
                        "round": round_idx,
                        "duration_ms": round((time.perf_counter() - tool_started_at) * 1000),
                        "tool_calls": completed_calls,
                    },
                )
            else:
                executed_calls = []
                have_tool_call = False

            if not have_tool_call and not result.content.strip():
                # Empty provider turns are neither a final answer nor an
                # action. Do not checkpoint an unusable blank assistant turn.
                outcome = self._set_outcome(
                    AgentRunTermination.EMPTY_RESPONSE,
                    round_idx,
                    detail="Model returned no tool calls and no formal content.",
                    output=result,
                )
                self._emit(
                    "agent", name, "agent:invalid_response",
                    "Model returned an empty response without tool calls",
                    data=outcome.to_dict(),
                )
                raise RuntimeError(outcome.detail)

            round_duration_ms = round((time.perf_counter() - round_started_at) * 1000)
            response_completed_at = time.time()
            tool_results: List[ToolResultInput] = []
            for tool_call, execution in executed_calls:
                if not tool_call.call_id:
                    raise ValueError(
                        f"tool call {tool_call.name!r} has no call_id; the durable "
                        "turn cannot correlate its result"
                    )
                raw_result = execution.result
                result_text = str(raw_result)
                if self.tool_result_transformer is not None:
                    result_text = self.tool_result_transformer(
                        tool_call.name,
                        tool_call.call_id,
                        result_text,
                    )
                tool_results.append(ToolResultInput(
                    call_id=tool_call.call_id,
                    tool_name=tool_call.name,
                    output=result_text,
                    images=(
                        tuple(raw_result.images)
                        if isinstance(raw_result, ImageToolResult)
                        else ()
                    ),
                    ok=(
                        not isinstance(raw_result, Exception)
                        and not (
                            isinstance(raw_result, dict)
                            and raw_result.get("ok") is False
                        )
                    ),
                    duration_ms=execution.duration_ms,
                    created_at=response_completed_at,
                ))
            round_usage = self._usage_data(copy_usage(result.usage))
            self._emit(
                "agent", name, "agent:round",
                f"Round {round_idx}, {len(result.tool_calls)} tool call(s)",
                data={
                    "round": round_idx,
                    "tool_call_count": len(result.tool_calls),
                    "tool_calls": [
                        {"name": tc.name, "args": tc.arguments}
                        for tc in result.tool_calls
                    ],
                    "usage": self._usage_data(self.usage),
                    "round_usage": round_usage,
                    "duration_ms": round_duration_ms,
                    "model_duration_ms": model_duration_ms,
                    "assistant_content": result.content,
                    "reasoning_content": result.reasoning_content,
                },
            )

            if verbose:
                print("\n", tool_results, "\n")

            turn_calls: List[ToolCallInput] = []
            for tool_call in result.tool_calls:
                if not tool_call.call_id:
                    raise ValueError(
                        f"tool call {tool_call.name!r} has no call_id; the durable "
                        "turn cannot correlate its result"
                    )
                turn_calls.append(ToolCallInput(
                    call_id=tool_call.call_id,
                    name=tool_call.name,
                    arguments=tool_call.arguments,
                ))
            turn = AssistantTurnInput(
                content=result.content,
                reasoning=result.reasoning_content,
                tool_calls=tuple(turn_calls),
                usage=result.usage,
                model_duration_ms=model_duration_ms,
                round_duration_ms=round_duration_ms,
                created_at=response_completed_at,
            )

            try:
                self.context_handler.add_assistant_message(
                    turn,
                    tool_results,
                    controller=(control if _supports_force_control(control) else None),
                )
                self.context_handler.apply_pending_branch_commands()
                self._drain_internal_usage(name)

                # A completed model response and its complete tool batch form
                # the smallest safe resume boundary.  Checkpoint it immediately
                # so a process crash, force-stop, or later model failure cannot
                # erase every turn produced by a long-running Agent invocation.
                self._save_context()
            except ContextSaveError as exc:
                commit_tools = [
                    {**entry, "status": "completed" if entry.get("ok") else "failed"}
                    for entry in completed_calls
                ]
                self._terminate_uncommitted_round(
                    round_idx,
                    phase="context_commit",
                    outcome="failed",
                    error=exc,
                    reason="context checkpoint could not be persisted",
                    stop_requested=self._control_stop_requested(control),
                    force_stopped=self._control_force_stopped(control),
                    partial=self._round_partial,
                    tools=commit_tools,
                    save_error=exc,
                )
                raise
            except Exception as exc:
                commit_tools = [
                    {**entry, "status": "completed" if entry.get("ok") else "failed"}
                    for entry in completed_calls
                ]
                self._terminate_uncommitted_round(
                    round_idx,
                    phase="context_commit",
                    outcome="failed",
                    error=exc,
                    reason=str(exc),
                    stop_requested=self._control_stop_requested(control),
                    force_stopped=self._control_force_stopped(control),
                    partial=self._round_partial,
                    tools=commit_tools,
                )
                raise
            self._emit(
                "agent",
                name,
                "agent:context_checkpoint",
                f"Persisted context checkpoint after round {round_idx}",
                data={"round": round_idx, "context_path": str(self.context_path or "")},
            )

            if self._completion_requested.is_set():
                outcome = self._set_outcome(
                    AgentRunTermination.WORKFLOW_COMPLETION,
                    round_idx,
                    output=result,
                )
                self._emit(
                    "agent", name, "agent:completion_requested",
                    f"Completed after terminal tool in round {round_idx}",
                    data=outcome.to_dict(),
                )
                break

            if self._stop_turn_requested.is_set():
                with self._termination_lock:
                    stop_reason = self._stop_turn_reason
                outcome = self._set_outcome(
                    AgentRunTermination.STOP_TURN,
                    round_idx,
                    detail=stop_reason,
                    output=result,
                )
                self._emit(
                    "agent", name, "agent:stop_turn",
                    "Stopped after reserved stop_turn tool",
                    data=outcome.to_dict(),
                )
                break

            # Persist before checking controls because stops are observed only
            # after a completed response and its complete tool batch.
            if control is not None and control.should_stop():
                outcome = self._set_outcome(
                    AgentRunTermination.USER_STOPPED,
                    round_idx,
                    output=result,
                )
                self._emit(
                    "agent", name, "agent:stopped",
                    f"Stopped after round {round_idx}",
                    data={**outcome.to_dict(), "round": round_idx,
                          "phase": "round_boundary", "committed": True,
                          "stop_requested": True,
                          "force_stopped": self._control_force_stopped(control)},
                )
                raise AgentRunStopped(
                    "Agent stopped after the current step",
                    last_output=result,
                )

            # Safe controls are intentionally observed after response
            # persistence and the complete tool batch, preserving one step.
            steers = control.drain_steers() if control is not None else []
            if steers:
                steer_messages = self._apply_steers(steers)
                steer_ids = [
                    steer_id for steer_id in
                    (getattr(steer, "steer_id", None) for steer in steers)
                    if isinstance(steer_id, str) and steer_id
                ]
                self._drain_internal_usage(name)
                message = steer_messages[-1]
                self._emit(
                    "agent", name, "agent:steer_applied",
                    f"Applied {len(steer_messages)} steering message(s)",
                    data={"round": round_idx, "messages": steer_messages, "steer_ids": steer_ids},
                )

            if not have_tool_call and not steers:
                self._set_outcome(
                    AgentRunTermination.FINAL_RESPONSE,
                    round_idx,
                    output=result,
                )
                break

        if result is not None and self.last_outcome is None:
            outcome = self._set_outcome(
                AgentRunTermination.ROUND_LIMIT,
                round_idx,
                detail="Maximum model-and-tool rounds reached before a terminal response.",
                output=result,
            )
            self._save_context()
            raise AgentRunLimitReached(outcome.detail)

        try:
            save_result = self._save_context()
        except ContextSaveError as exc:
            # The last completed round was already checkpointed inside the
            # loop; a redundant final save failure must not fabricate a new
            # uncommitted round card.
            raise
        if verbose:
            if not save_result:
                print("Context saving failed.")
            else:
                print("Context saved at: ", self.context_path)

        self._drain_internal_usage(name)

        self._emit(
            "agent", name, "agent:complete",
            f"Completed in {round_idx} round(s), "
            f"{self.usage.total_tokens} total tokens",
            data={
                "rounds": round_idx,
                "usage": self._usage_data(self.usage),
                "output_len": len(result.content) if result else 0,
                "outcome": self.last_outcome.to_dict() if self.last_outcome else None,
            },
        )

        if result is None:
            raise RuntimeError("Agent completed without a model response")
        return result

    def close(self) -> None:
        """Release sub-interpreter resources held by the tool executor."""
        self.tool_executor.close()

    def clear_context(self) -> None:
        """
        Clear context.
        """
        self.context_handler.clear_context()
