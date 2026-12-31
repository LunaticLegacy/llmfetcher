"""``ContextHandlerLinear``: a durable flat transcript with compaction.

History is kept verbatim until compaction is triggered (by exceeding
``max_context_threshold``), at which point active messages are replaced with a
single ``ContextSummaryItem``. The raw messages are retained in ``archive`` as
an append-only persistence record.

This module owns only the stateful orchestration. Serialization lives in
``codec.py``, compaction planning in ``compaction.py``, message assembly in
``assembly.py``, durable row access in ``storage.py`` and bounded paging in
``paging.py``.
"""

from __future__ import annotations

import json
import os
import tempfile
import sqlite3
import inspect
from types import SimpleNamespace
import time
import uuid
from dataclasses import replace, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, cast, override

from ..base import ContextHandler, checkpoint_lock, replace_checkpoint
from ..durable import DurableContextStore, ContextConflictError, is_durable_pointer, read_context_metadata
from ..compaction_history import CompactionAttemptObserver
from ...llm_types.request import RemoteRequestSnapshot
from ...llm_types import LLMRequestCancelled
from ..composer import ContextBlock, ContextBlockSource, ContextPosition, ContextSnapshot
from ..storage import (
    ContextStorage,
    SQLiteContextStorage,
    is_sqlite_context_pointer,
)
from ...llm_types import (
    AssistantContextItem,
    AssistantTurnInput,
    ContextItem,
    ContextItemId,
    ContextSummaryItem,
    JsonObject,
    JsonValue,
    LLMOutput,
    RequestMessage,
    TokenUsage,
    ToolCallRecord,
    ToolResultId,
    ToolResultInput,
    ToolResultRecord,
    UserContextItem,
)
from ...multimodal import UserMessage, validate_images
from ...usage_ledger import UsageRecord, copy_usage, drain_records
from ...execution.control import ExecutionController
from .assembly import ContextAssembler
from .codec import (
    context_item_from_dict,
    context_item_to_dict,
    tool_result_from_dict,
    tool_result_to_dict,
)
from .compaction import (
    _COMPACTION_INPUT_CHAR_LIMIT,
    _COMPACTION_OUTPUT_MAX_TOKENS,
    CompactionFetcher,
    CompactionRequestPreview,
    build_request_preview,
    estimate_context_size,
    parse_compacted_abstract,
)




_RESUME_PHASE_LABELS = {
    "model_generation": "模型生成",
    "tool_arguments": "工具参数生成",
    "tool_execution": "工具执行",
    "context_commit": "上下文提交",
}

def _bounded_text(value: object, limit: int = 160) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit - 1] + "…"

def _sanitize_resume_context(info: dict[str, object]) -> dict[str, object]:
    """Keep bounded, credential-free continuation facts in handler metadata."""
    def tool_entry(raw: object) -> dict[str, object] | None:
        if not isinstance(raw, dict):
            return None
        name = _bounded_text(raw.get("name"), 80)
        if not name:
            return None
        entry: dict[str, object] = {"name": name}
        for key in ("call_id", "status", "error"):
            value = raw.get(key)
            if value is not None:
                entry[key] = _bounded_text(value, 120)
        arguments = raw.get("arguments", raw.get("args"))
        if arguments is not None:
            try:
                rendered = json.dumps(arguments, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                rendered = str(arguments)
            entry["arguments"] = _bounded_text(rendered, 240)
        return entry
    result: dict[str, object] = {}
    for key in ("round", "phase", "outcome", "reason"):
        value = info.get(key)
        if value is not None:
            result[key] = _bounded_text(value, 240) if key in {"phase", "outcome", "reason"} else value
    error = info.get("error")
    if isinstance(error, dict):
        result["error"] = {
            "type": _bounded_text(error.get("type"), 80),
            "message": _bounded_text(error.get("message"), 240),
        }
    elif error:
        result["error"] = {"type": "Error", "message": _bounded_text(error, 240)}
    for key in ("completed_tools", "failed_tools", "unconfirmed_tools", "not_started_tools"):
        raw_items = info.get(key)
        if isinstance(raw_items, (list, tuple)):
            kept = [item for item in (tool_entry(raw) for raw in raw_items) if item is not None]
            if kept:
                result[key] = kept
    return result

def format_resume_note(info: dict[str, object]) -> str:
    """Render the concise continuation instruction for one terminated round."""
    phase = str(info.get("phase") or "unknown")
    phase_label = _RESUME_PHASE_LABELS.get(phase, phase)
    outcome = str(info.get("outcome") or "interrupted")
    reason = _bounded_text(info.get("reason"), 200)
    lead = f"上一轮未提交的调用在「{phase_label}」阶段终止（{outcome}）"
    if reason:
        lead += f"：{reason}"
    lines = [lead + "。模型上下文只保留最后一次完整提交，未完成轮次仅作为执行历史保留。"]
    def render_tools(label: str, items: object) -> str | None:
        if not isinstance(items, list) or not items:
            return None
        parts = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "tool")
            args = item.get("arguments")
            detail = f"{name}({args})" if args else name
            status = item.get("status")
            if status:
                detail += f"[{status}]"
            parts.append(detail)
        return f"{label}：" + "；".join(parts)
    completed = render_tools("已完成的操作", info.get("completed_tools"))
    failed = render_tools("失败的操作", info.get("failed_tools"))
    unconfirmed = render_tools("结果未确认的操作", info.get("unconfirmed_tools"))
    not_started = render_tools("尚未开始的操作", info.get("not_started_tools"))
    for line in (completed, failed):
        if line:
            lines.append(line + "。")
    if unconfirmed:
        lines.append(unconfirmed + "。这些副作用可能已经发生；重试前先核对实际状态，禁止盲目重放写操作。")
    if not_started:
        lines.append(not_started + "。")
    error = info.get("error")
    if isinstance(error, dict) and error.get("message"):
        kind = str(error.get("type") or "Error")
        lines.append(f"错误：{kind}: {_bounded_text(error.get('message'), 240)}。")
    lines.append("请基于最后一次完整提交继续，并在需要重试前核对待核查项。")
    return "\n".join(lines)


class ContextHandlerLinear(ContextHandler):
    """A simple context handler that stores messages in a flat list.

    History is kept verbatim until compaction is triggered (by exceeding
    *max_context_threshold*), at which point active messages are replaced
    with a single ``ContextSummaryItem``.  The raw
    messages are retained in ``archive`` as an append-only persistence
    record; they are deliberately not sent on normal model requests.

    Timeline (round counter) is managed internally as ``_round``,
    monotonically increasing on every ``add_user_message`` /
    ``add_assistant_message`` call.
    """

    def __init__(
        self,
        compacting_llmfetcher_handler: CompactionFetcher,
        max_context_threshold: int = 262144,
        compaction_input_char_limit: int = _COMPACTION_INPUT_CHAR_LIMIT,
        compaction_output_max_tokens: int = _COMPACTION_OUTPUT_MAX_TOKENS,
        event_hook: Optional[Callable[[str, str, dict], None]] = None,
        storage: ContextStorage | None = None,
        keep_recent: int = 0,
    ) -> None:
        """
        Initiate the context handler.

        Args:
            compacting_llm_handler:
                Instance of LLMFetcher for compacting.
            max_context_threshold:
                When the length of context exceeded this number, compact it.
            compaction_input_char_limit:
                Maximum transcript size sent to the standalone compactor.
            compaction_output_max_tokens:
                Maximum generated tokens requested from the compactor.
            event_hook:
                Optional observer invoked synchronously with
                ``(event_type, message, data)`` for each compaction lifecycle
                stage (started / success / failed / skipped). A raising hook
                is isolated so a broken observer never breaks compaction.
            storage:
                Durable row store; defaults to the SQLite implementation.
            keep_recent:
                Default number of newest active entries compaction keeps
                verbatim instead of summarising. ``0`` summarises the whole
                active transcript. Overridable per call through
                :meth:`compact`.

        Raises:
            ValueError: If either compaction budget is not positive.
        """
        super().__init__()

        self.llm_handler = compacting_llmfetcher_handler
        self.storage: ContextStorage = storage or SQLiteContextStorage()
        self.compress_threshold: int = max_context_threshold
        if compaction_input_char_limit <= 0 or compaction_output_max_tokens <= 0:
            raise ValueError("compaction budgets must be greater than zero")
        self.compaction_input_char_limit = compaction_input_char_limit
        self.compaction_output_max_tokens = compaction_output_max_tokens
        self.keep_recent = max(0, int(keep_recent))

        self.abstract: Optional[ContextSummaryItem] = None
        self.messages: List[ContextItem] = []
        # Raw messages which have left the active model context through a
        # successful compaction.  This is a durable source record for future
        # retrieval / re-compaction, not another prompt buffer.
        self.archive: List[ContextItem] = []
        # Complete tool results addressed by the active assistant items.  The
        # transcript holds only a ``ToolResultId`` reference; resolution goes
        # through :meth:`resolve_tool_result`, which fails on a dangling id.
        self.tool_results: dict[str, ToolResultRecord] = {}
        # Results already committed to the durable row store, so an ordinary
        # save never rewrites them.
        self._persisted_result_ids: set[str] = set()
        # Forward-compatible checkpoint metadata survives ordinary Agent
        # load/save cycles so context editing and graph commit state are not
        # silently discarded by the linear serializer.
        self.checkpoint_generation: str | None = None
        self.graph_checkpoint: str | None = None
        self.context_editing: dict[str, object] = {}
        self._usage_records: list[UsageRecord] = []
        # In-memory diagnostics supplement (not replace) durable failed-attempt
        # records when a checkpoint is bound. Memory-only handlers keep the
        # same diagnostic interface without creating files.
        self.last_compaction_error: Optional[str] = None
        self.last_compaction_raw: Optional[str] = None

        # Optional compaction lifecycle observer (event_type, message, data).
        self.event_hook: Optional[Callable[[str, str, dict], None]] = event_hook

        # Internal round counter — timeline for every added message.
        self._round: int = 0
        # Set by a successful compaction so the next build_messages() appends
        # a derived resume user turn (never stored, never persisted).
        self._pending_resume: bool = False
        # Explicit continuation metadata for an uncommitted terminated round.
        # ``pending_resume_context`` is recorded at termination; the next
        # explicit run consumes it into a concise derived ``resume_note``.
        # Neither field enters the model transcript as a durable turn.
        self.pending_resume_context: dict[str, object] | None = None
        self.resume_note: str | None = None
        # SQLite checkpoint high-water marks mean ordinary saves append only
        # newly created timeline rows instead of rewriting the transcript.
        self._storage_message_high_water = 0
        self._storage_archive_high_water = 0
        # Highest timeline successfully committed (or every in-memory item for
        # an unbound handler).  discard_uncommitted() relies on this instead of
        # storage high-water marks so memory-only handlers keep prior commits.
        self._committed_timeline = 0
        self._checkpoint_loaded = False
        self._checkpoint_path: Path | None = None
        self._checkpoint_writer = None
        self._durable: DurableContextStore | None = None
        self._context_id: str | None = None
        self._revision: int | None = None
        self._legacy_format = False
        self._handler_id = "linear"
        self.execution_id: str | None = None
        self._pending_compaction: str | None = None
        self.last_mirror_error: Exception | None = None
        self._starting_compaction = None


    # -- public API ---------------------------------------------------------
    # System prompt should NOT be included in this context manager.

    @override
    def clear_context(self):
        """Clear all conversation entries and restart timeline numbering.

        Returns:
            ``True`` after the in-memory context and round counter are reset.
        """
        self.abstract = None
        self.messages = []
        self.archive = []
        self.tool_results = {}
        self._persisted_result_ids = set()
        self._round = 0
        self._pending_resume = False
        self.pending_resume_context = None
        self.resume_note = None
        self._usage_records.clear()
        self._storage_message_high_water = 0
        self._storage_archive_high_water = 0
        self._committed_timeline = 0
        self._checkpoint_loaded = False
        return True

    def drain_usage_records(self) -> list[UsageRecord]:
        """Return completed internal-call usage records exactly once."""
        return drain_records(self._usage_records)


    def set_compaction_event_hook(
        self,
        hook: Optional[Callable[[str, str, dict], None]],
    ) -> None:
        """Attach or detach the compaction lifecycle event observer.

        The hook receives ``(event_type, message, data)`` synchronously for
        every compaction stage (:data:`context:compact_started`,
        ``context:compact_success``, ``context:compact_failed`` or
        ``context:compact_skipped``). Passing ``None`` detaches it. A raising
        hook is isolated by :meth:`_emit_compaction_event`, so a broken
        observer can never corrupt or conceal a compaction attempt.
        """
        self.event_hook = hook

    def _emit_compaction_event(
        self,
        event_type: str,
        message: str,
        data: Dict[str, Any],
    ) -> None:
        """Notify the attached observer, isolating any observer failure.

        Args:
            event_type: Machine-readable compaction lifecycle event name.
            message: Human-readable compaction status description.
            data: Structured payload for the browser (round, sizes, ratios).
        """
        if getattr(self,'_active_compaction_id',None):data={**data,'compaction_id':self._active_compaction_id}
        hook = self.event_hook
        if hook is None:
            return
        try:
            hook(event_type, message, data)
        except Exception as error:
            from ...events import TracePersistenceError
            if isinstance(error, TracePersistenceError): raise
            # A broken observer must not conceal or corrupt the compaction.
            pass


    @override
    def add_user_message(
        self,
        message: "str | UserMessage",
    ) -> None:
        """
        Append an User input to conversation history.

        The timeline is assigned automatically from the internal
        round counter (``_round``).

        Args:
            message: The original user input; a
                :class:`~llmfetcher.multimodal.UserMessage` also carries
                durable image references that are preserved verbatim.
        """
        self._round += 1
        self.messages.append(UserContextItem(
            item_id=ContextItemId.new(),
            timeline=self._round,
            content=str(message),
            images=tuple(validate_images(message.images)) if isinstance(message, UserMessage) else (),
        ))
        # A real user turn supersedes any derived resume prompt left by a
        # previous compaction.
        self._pending_resume = False
        if not self._checkpoint_loaded and self._checkpoint_path is None and self._durable is None and not self._legacy_format:
            # A memory-only handler has no separate commit step: appending a
            # real user turn makes it part of the committed transcript.
            self._committed_timeline = max(self._committed_timeline, self._round)

    @override
    def add_assistant_message(
        self,
        turn: AssistantTurnInput,
        tool_results: Sequence[ToolResultInput] = (),
        *,
        controller: ExecutionController | None = None,
    ) -> None:
        """Append one durable assistant turn to the conversation history.

        The turn stores a ``result_id`` reference per executed call; the
        complete output goes into ``tool_results`` so the transcript never
        embeds tool text. After appending, triggers compaction when the
        estimated context size exceeds ``compress_threshold``.

        Args:
            turn: The original assistant output plus its calls, usage and
                timing.
            tool_results: Completed results for the calls in *turn*, matched
                by ``call_id``.
            controller: Optional cancellation source for automatic compaction.

        Raises:
            ValueError: If two results share a ``call_id``, or a result
                answers no call in *turn*.
        """
        self._round += 1
        results_by_call: dict[str, ToolResultInput] = {}
        for result in tool_results:
            if result.call_id in results_by_call:
                raise ValueError(
                    f"duplicate tool result for call_id {result.call_id!r}"
                )
            results_by_call[result.call_id] = result
        unmatched = set(results_by_call) - {call.call_id for call in turn.tool_calls}
        if unmatched:
            raise ValueError(
                "tool results answer no call in this turn: "
                f"{sorted(unmatched)!r}"
            )

        records: list[ToolCallRecord] = []
        for call in turn.tool_calls:
            result = results_by_call.get(call.call_id)
            result_id: ToolResultId | None = None
            if result is not None:
                result_id = ToolResultId.new()
                self.tool_results[result_id.value] = ToolResultRecord(
                    result_id=result_id,
                    call_id=result.call_id,
                    tool_name=result.tool_name,
                    output=result.output,
                    images=tuple(result.images),
                    ok=result.ok,
                    duration_ms=result.duration_ms,
                    created_at=result.created_at,
                )
            records.append(ToolCallRecord(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                result_id=result_id,
            ))

        self.messages.append(AssistantContextItem(
            item_id=ContextItemId.new(),
            timeline=self._round,
            content=turn.content,
            reasoning=turn.reasoning,
            tool_calls=tuple(records),
            usage=turn.usage,
            model_duration_ms=turn.model_duration_ms,
            round_duration_ms=turn.round_duration_ms,
            created_at=turn.created_at,
        ))
        # A durable assistant turn is the new complete commit; a temporary
        # continuation note must not accompany later unrelated requests.
        self.resume_note = None
        if not self._checkpoint_loaded and self._checkpoint_path is None and self._durable is None and not self._legacy_format:
            # No persistence boundary owns this transcript yet: appending the
            # assistant turn is itself the commit.
            self._committed_timeline = max(self._committed_timeline, self._round)

        # Auto-trigger compaction when context exceeds threshold.
        context_size: int = self._estimate_context_size()
        if context_size > self.compress_threshold:
            self.compact(controller=controller)

    def resolve_tool_result(self, result_id: ToolResultId) -> ToolResultRecord:
        """Return the stored result a durable tool call references.

        Args:
            result_id: Reference carried by an assistant tool call.

        Returns:
            The complete stored result record.

        Raises:
            KeyError: When no result was stored for this reference.
        """
        try:
            return self.tool_results[result_id.value]
        except KeyError:
            raise KeyError(
                f"no stored tool result for {result_id.value!r}"
            ) from None

    def compact(
        self,
        *,
        controller: ExecutionController | None = None,
        keep_recent: int | None = None,
    ) -> bool:
        """Compress the conversation history into a single abstract.

        Sends the current messages to the LLM with the compaction
        schema prompt, parses the response, and replaces the summarised
        messages with the compacted ``ContextSummaryItem`` (stored in
        ``self.abstract``).

        Args:
            controller: Optional cancellation source for the compactor call.
            keep_recent: Number of newest active entries to keep verbatim
                instead of summarising them; ``None`` uses this handler's
                configured default. Retained entries stay in the active
                transcript and are excluded from the abstract's
                ``source_timeline``. ``0`` archives the whole active
                transcript (the original behaviour), and so does any value at
                or above its length, because at least one entry is always
                summarised.

        Returns:
            ``True`` on successful compaction, ``False`` otherwise
            (e.g. no messages to compact, or the LLM call / parsing
            failed). On failure, ``last_compaction_error`` describes the
            reason and ``last_compaction_raw`` retains an unparseable model
            content response for the current process only.
        """
        self._active_compaction_id=None
        if not self.messages:
            self.last_compaction_error = "No active messages are available to compact."
            self.last_compaction_raw = None
            self._emit_compaction_event(
                "context:compact_skipped",
                f"Context compaction skipped (round {self._round}): no active messages",
                {"round": self._round, "reason": self.last_compaction_error},
            )
            return False

        # Clear stale diagnostics before every independent compaction attempt.
        self.last_compaction_error = None
        self.last_compaction_raw = None
        started_at = time.time()
        round_index = self._round

        # Retaining a verbatim tail moves the summarise/archive boundary: only
        # the entries before it are summarised and archived, so the newest
        # turns stay intact in the active transcript.  At least one entry is
        # always summarised, otherwise compaction would report success while
        # archiving nothing and the next round would compact again forever.
        policy = self.keep_recent if keep_recent is None else int(keep_recent)
        keep = max(0, min(policy, len(self.messages) - 1))
        boundary = len(self.messages) - keep
        archived_messages = self.messages[:boundary]
        retained_messages = self.messages[boundary:]

        # Provenance is owned by the context handler, never by the model.
        # The next abstract includes the preceding abstract in its prompt, so
        # retain its full source range plus the items this abstract actually
        # replaces; a retained tail is not part of that range.
        source_item_ids: List[ContextItemId] = []
        source_timelines: List[int] = []
        source_result_ids: List[ToolResultId] = []
        if self.abstract is not None:
            source_item_ids.extend(self.abstract.source_item_ids)
            source_timelines.extend(self.abstract.source_timeline)
            source_result_ids.extend(self.abstract.source_result_ids)
        for item in archived_messages:
            source_item_ids.append(item.item_id)
            source_timelines.append(item.timeline)
            if item.kind == "assistant":
                assistant = cast(AssistantContextItem, item)
                source_result_ids.extend(
                    call.result_id
                    for call in assistant.tool_calls
                    if call.result_id is not None
                )

        request_preview = self.compaction_request_preview()
        compaction_input = request_preview.text
        context_size = self._estimate_context_size()
        compaction_id=None;observer=None;observer_options={};logical=False
        if self._checkpoint_path is not None and isinstance(self.storage,SQLiteContextStorage) and not self._legacy_format:
            boundary={'archive':[{'item_id':item.item_id.value,'timeline':item.timeline} for item in archived_messages],
                      'retain':[{'item_id':item.item_id.value,'timeline':item.timeline} for item in retained_messages]}
            compaction_id=uuid.uuid4().hex
            self._starting_compaction=(compaction_id,asdict(request_preview),boundary,self.execution_id,
                'threshold' if context_size>self.compress_threshold else 'manual')
            try:self._write_boundary()
            except BaseException as error:
                if self._durable is not None:
                    self._durable.terminate(compaction_id,'failed',{'stage':'prepare','type':type(error).__name__,'message':str(error)[:1000]})
                raise
            finally:self._starting_compaction=None
            logical='attempt_observer' not in inspect.signature(self.llm_handler.fetch_stream).parameters
            observer=CompactionAttemptObserver(self._durable,compaction_id,logical=logical,event_hook=self._emit_compaction_event)
            if not logical:observer_options['attempt_observer']=observer

        context_size = self._estimate_context_size()
        self._active_compaction_id=compaction_id
        self._emit_compaction_event(
            "context:compact_started",
            f"Context compaction started (round {round_index})",
            {
                "round": round_index,
                "context_size": context_size,
                "compaction_input_characters": len(compaction_input),
                "compress_threshold": self.compress_threshold,
                "ratio": round(
                    100.0 * context_size / self.compress_threshold, 1
                ) if self.compress_threshold else 0.0,
            },
        )
        try:
            stream_usage = TokenUsage()
            chunks: list[str] = []
            if observer is not None and logical:
                backend=getattr(self.llm_handler,'default_backend_config',SimpleNamespace(provider='custom',name='custom',model='unknown'))
                observer.started(backend,RemoteRequestSnapshot(model=backend.model,
                    messages=[{'role':'system','content':request_preview.system_prompt},{'role':'user','content':request_preview.text}],
                    temperature=request_preview.temperature,max_tokens=request_preview.max_tokens,stream=True))
            for chunk in self.llm_handler.fetch_stream(
                msg=request_preview.text,
                system_prompt=request_preview.system_prompt,
                temperature=request_preview.temperature,
                max_tokens=request_preview.max_tokens,
                context_handler=None,
                usage_sink=stream_usage,
                controller=controller,
                **observer_options,
            ):
                # Issue 7: never emit one lifecycle event per streamed
                # chunk.  The compaction transcript keeps only the opening
                # (compact_started) and terminal (success/failed) events so
                # the durable trace stays readable and compact.
                chunks.append(chunk)
            if observer is not None and logical:observer.completed("".join(chunks),stream_usage)
            result = LLMOutput(
                content="".join(chunks),
                provider=self.llm_handler.default_backend_config.provider,
                backend_name=self.llm_handler.default_backend_config.name,
                model=self.llm_handler.default_backend_config.model,
                usage=stream_usage,
            )
        except BaseException as exc:
            if observer is not None:
                if logical:observer.failed(exc)
                self._durable.terminate(compaction_id,'cancelled' if isinstance(exc,LLMRequestCancelled) or not isinstance(exc,Exception) else 'failed',{'stage':'request','type':type(exc).__name__,'message':str(exc)[:1000]})
            self.last_compaction_error = f"Compaction model request failed: {exc}"
            self._emit_compaction_event(
                "context:compact_failed",
                f"Context compaction failed (round {round_index}): {self.last_compaction_error}",
                {
                    "round": round_index,
                    "error": self.last_compaction_error,
                    "duration_ms": round((time.time() - started_at) * 1000),
                },
            )
            raise
        # Account for the compaction LLM call in the reported usage.
        self.record_usage(result.usage)
        self._usage_records.append(UsageRecord("compaction", copy_usage(result.usage)))
        compacted_raw: str = result.content

        if not compacted_raw.strip():
            if compaction_id:self._durable.terminate(compaction_id,'failed',{'stage':'parse','message':'empty response'})
            self.last_compaction_error = "Compaction model returned an empty content field."
            self._emit_compaction_event(
                "context:compact_failed",
                f"Context compaction failed (round {round_index}): {self.last_compaction_error}",
                {
                    "round": round_index,
                    "error": self.last_compaction_error,
                    "duration_ms": round((time.time() - started_at) * 1000),
                },
            )
            return False

        abstract_msg = parse_compacted_abstract(compacted_raw)
        if not abstract_msg:
            if compaction_id:self._durable.terminate(compaction_id,'failed',{'stage':'parse','message':'no usable context_abstract'})
            self.last_compaction_error = (
                "Compaction model response did not contain a usable "
                "<context_abstract> element."
            )
            self.last_compaction_raw = compacted_raw
            self._emit_compaction_event(
                "context:compact_failed",
                f"Context compaction failed (round {round_index}): {self.last_compaction_error}",
                {
                    "round": round_index,
                    "error": self.last_compaction_error,
                    "raw_retained": bool(self.last_compaction_raw),
                    "duration_ms": round((time.time() - started_at) * 1000),
                },
            )
            return False

        # Count archived messages from the boundary computed before the
        # compactor ran.
        archived_count = len(archived_messages)
        previous=(self.abstract,list(self.messages),list(self.archive),self._pending_resume)
        self.abstract = ContextSummaryItem(
            item_id=ContextItemId.new(),
            timeline=self._round,
            abstract=abstract_msg,
            source_item_ids=tuple(source_item_ids),
            source_timeline=tuple(source_timelines),
            source_result_ids=tuple(source_result_ids),
        )
        # Only archive after the compactor response has been parsed.  A
        # failed compaction must leave the active context wholly intact.
        self.archive.extend(archived_messages)
        self.messages = retained_messages

        # Archiving every active message would otherwise leave the next
        # request as system-only (agent prompt + compacted abstract) and some
        # providers return an empty completion for a request with no user turn
        # (rejected as EMPTY_RESPONSE).  Mark the handler so the next
        # build_messages() appends a derived resume user turn - but only when
        # nothing was retained, since a verbatim tail already supplies the
        # user-visible turn.  The resume prompt is intentionally NOT stored in
        # ``messages``: it must not consume a timeline slot, must not be
        # re-archived by a later compaction, and must not be persisted.
        self._pending_resume = not self.messages
        if compaction_id:
            try:
                self._durable.generated(compaction_id,observer.winning,context_item_to_dict(self.abstract))
                self._pending_compaction=compaction_id
                self._emit_compaction_event('context:compact_generated','Compaction summary generated',{'round':round_index,'summary_id':self.abstract.item_id.value})
                self._write_boundary()
            except BaseException as error:
                self.abstract,self.messages,self.archive,self._pending_resume=previous;self._pending_compaction=None
                self._durable.terminate(compaction_id,'superseded' if isinstance(self.last_save_error,ContextConflictError) else 'failed',{'stage':'commit','type':type(error).__name__,'message':str(error)[:1000]})
                raise
            self._emit_compaction_event('context:compact_committed','Compaction context committed',{'round':round_index,'checkpoint_generation':self.checkpoint_generation})
        self._emit_compaction_event(
            "context:compact_success",
            f"Context compaction completed (round {round_index}): "
            f"{archived_count} message(s) -> 1 abstract "
            f"({len(retained_messages)} retained)",
            {
                "round": round_index,
                "archived_messages": archived_count,
                "retained_messages": len(retained_messages),
                "abstract_characters": len(abstract_msg),
                "abstract_preview": abstract_msg[:400],
                # The chat page renders the real summary body; the 400-char
                # preview stays for the compact metric cards.
                "abstract": abstract_msg,
                "source_timeline": source_timelines,
                "duration_ms": round((time.time() - started_at) * 1000),
            },
        )
        return True

    # -- terminated-round continuation notes --------------------------------

    def record_resume_context(self, info: dict[str, object]) -> None:
        """Remember why a round terminated without committing transcript rows.

        The descriptor is persisted in handler metadata, never as a model
        message.  It becomes a concise ``resume_note`` only when an explicit
        continuation starts through :meth:`activate_resume_note`.
        """
        self.pending_resume_context = _sanitize_resume_context(info)
        self.resume_note = None

    def activate_resume_note(self) -> str | None:
        """Consume a pending termination descriptor into one derived note.

        Called only at the start of an explicit Agent run/revive.  Returns
        ``None`` when the previous invocation committed normally.
        """
        if self.pending_resume_context is None:
            return self.resume_note
        note = format_resume_note(self.pending_resume_context)
        self.pending_resume_context = None
        self.resume_note = note
        return note

    def begin_explicit_run(self) -> str | None:
        """Consume a resume descriptor only for a new explicit Agent run.

        The note is written into the checkpoint immediately so a crash after
        activation still leaves the continuation context available.  When no
        checkpoint is bound, the in-memory note is sufficient.
        """
        activated = self.activate_resume_note()
        if activated and self._checkpoint_path is not None:
            try:
                self.save(self._checkpoint_path)
            except Exception:
                pass
        return activated

    def discard_uncommitted(self) -> None:
        """Drop transcript rows that were never committed to durable storage.

        An incomplete model/tool round may have appended a user or assistant
        item in memory before force-stop or save failure.  The model context
        must keep only the last complete commit, so those rows are discarded
        before the pending continuation descriptor is stored.
        """
        committed = self._committed_timeline
        kept: list[ContextItem] = []
        discarded_result_ids: set[str] = set()
        for item in self.messages:
            if item.timeline <= committed:
                kept.append(item)
                continue
            if item.kind == "assistant":
                for call in cast(AssistantContextItem, item).tool_calls:
                    if call.result_id is not None:
                        discarded_result_ids.add(call.result_id.value)
        self.messages = kept
        for result_id in discarded_result_ids:
            if result_id not in self._persisted_result_ids:
                self.tool_results.pop(result_id, None)
        # Never reuse a timeline already written to a row store; an uncommitted
        # legacy save can advance the storage high-water mark before its pointer
        # replacement fails.
        self._round = max(committed, self._storage_message_high_water)
        self.resume_note = None

    def get_prev_messages(self) -> List[ContextItem]:
        """Return the stored conversation history."""
        result: List[ContextItem] = list(self.messages)
        if self.abstract is not None:
            result.insert(0, self.abstract)
        return result

    @override
    def build_messages(self, *, system_prompt: str | None = None) -> List[RequestMessage]:
        """Build context messages for an LLM request.

        Returns the complete provider-neutral request sequence. The system
        prompt is included here so composed handlers control semantic order.

        Returns:
            The complete provider-neutral request sequence, with tool calls
            and the derived post-compaction resume turn included where
            applicable.
        """
        assembled = ContextAssembler(self).assemble(
            self.get_prev_messages(),
            placement=self.tool_result_placement,
            pending_resume=self._pending_resume,
        )
        messages = list(assembled.messages)
        if system_prompt:
            messages.insert(0, RequestMessage(role="system", content=system_prompt))
        if self.resume_note:
            messages.append(RequestMessage(role="user", content=self.resume_note))
        return messages

    def block_source_catalog(self) -> tuple[ContextBlockSource, ...]:
        """Declare the transcript slots even when a slot has no item.

        ``linear.current_input`` is emitted only while the active window holds
        a user item, and compaction archives that item. A saved order must
        still know the source exists, otherwise the slot cannot be positioned
        and cannot be restored.

        Returns:
            The three transcript slots in emission order.
        """
        return (
            ContextBlockSource("linear.previous", ContextPosition.PREVIOUS),
            ContextBlockSource("linear.last_round", ContextPosition.LAST_ROUND),
            ContextBlockSource("linear.current_input", ContextPosition.CURRENT_INPUT),
        )

    def build_blocks(self, snapshot: ContextSnapshot) -> list[ContextBlock]:
        """Project the linear transcript into Composer ordering slots.

        A trailing user item is the current input and the newest assistant
        item before it is the last completed round. Once an assistant turn
        follows a user item, that user item is history: it keeps its place
        ahead of the reply instead of being promoted back to ``current_input``
        on every later round of the same run. Older items stay in the
        previous-context slot. A summary item has no role, so grouping keys on
        ``kind``; each group is rendered by the shared assembler, which keeps
        tool calls and their results paired.
        """
        entries = list(self.get_prev_messages())
        current_index: int | None = (
            len(entries) - 1
            if entries and entries[-1].kind == "user"
            else None
        )

        last_assistant_index: int | None = None
        search_end = current_index if current_index is not None else len(entries)
        for index in range(search_end - 1, -1, -1):
            if entries[index].kind == "assistant":
                last_assistant_index = index
                break

        previous = [
            item for index, item in enumerate(entries)
            if index not in {current_index, last_assistant_index}
        ]
        last_round = [entries[last_assistant_index]] if last_assistant_index is not None else []
        current = [entries[current_index]] if current_index is not None else []
        blocks: list[ContextBlock] = []

        def add(
            items: List[ContextItem],
            position: ContextPosition,
            source: str,
            *,
            resume: bool = False,
        ) -> None:
            assembled = ContextAssembler(self).assemble(
                items,
                placement=self.tool_result_placement,
                pending_resume=resume,
            )
            for message in assembled.messages:
                blocks.append(ContextBlock(
                    role=message.role,
                    content=message.content or "",
                    source=source,
                    position=position,
                    message=message,
                ))

        add(previous, ContextPosition.PREVIOUS, "linear.previous", resume=self._pending_resume and not current)
        add(last_round, ContextPosition.LAST_ROUND, "linear.last_round")
        add(current, ContextPosition.CURRENT_INPUT, "linear.current_input")
        if self.resume_note:
            message = RequestMessage(role="user", content=self.resume_note)
            blocks.append(ContextBlock(
                role=message.role,
                content=message.content or "",
                source="linear.current_input",
                position=ContextPosition.CURRENT_INPUT,
                message=message,
            ))
        return blocks

    # -- compaction helpers ------------------------------------------------

    def _estimate_context_size(self) -> int:
        """Estimate the serialized size of this handler's next request.

        Measures the messages :meth:`build_messages` would send, so trimming
        is reflected and one oversized tool result cannot inflate the estimate
        beyond what the model would actually receive.

        Returns:
            Total serialized character length of the next request messages.
        """
        return estimate_context_size(self.build_messages())

    def compaction_request_preview(self) -> CompactionRequestPreview:
        """Build the exact compaction request parameters without sending them.

        Returns:
            Bounded input text and the fixed model parameters that
            :meth:`compact` would use for its next provider request.
        """
        return build_request_preview(
            self.build_messages(),
            input_char_limit=self.compaction_input_char_limit,
            output_max_tokens=self.compaction_output_max_tokens,
            threshold=self.compress_threshold,
            round=self._round,
        )

    def _build_compaction_input(self) -> str:
        """Render the bounded transcript one summary request would carry.

        Returns:
            The exact compaction user-message text for this handler's state.
        """
        return self.compaction_request_preview().text

    # -- persistence -------------------------------------------------------

    @override
    def save(
        self,
        path: str | Path,
        *,
        checkpoint_generation: str | None = None,
        graph_checkpoint: str | None = None,
    ) -> bool:
        """Persist metadata plus only newly-created transcript rows.

        Args:
            path: Destination file path.
            checkpoint_generation: Optional generation selected by a composed
                handler coordinating multiple durable files.
            graph_checkpoint: Optional immutable graph filename committed by
                a composed graph handler.

        Returns:
            ``True`` on success, ``False`` on write failure.
        """
        if not path:
            self.last_save_error = ValueError("context checkpoint path is required")
            return False

        target = Path(path)
        with checkpoint_lock(target):
            return self._save_locked(target, checkpoint_generation=checkpoint_generation, graph_checkpoint=graph_checkpoint)

    def _save_locked(self, target: Path, *, checkpoint_generation: str | None = None, graph_checkpoint: str | None = None) -> bool:
        if isinstance(self.storage, SQLiteContextStorage) and not self._legacy_format:
            return self._save_durable(target,checkpoint_generation=checkpoint_generation,graph_checkpoint=graph_checkpoint)
        try:
            self.last_save_error = None
            generation = checkpoint_generation or uuid.uuid4().hex
            database = target.with_suffix(target.suffix + ".sqlite3")
            self._save_sqlite_rows(database)
            data: JsonObject = {
                "storage": "sqlite",
                "database": database.name,
                "checkpoint_generation": generation,
                "compress_threshold": self.compress_threshold,
                "round": self._round,
                "abstract": (
                    context_item_to_dict(self.abstract)
                    if self.abstract is not None
                    else None
                ),
                "message_count": self.storage.count(database, "messages"),
                "archive_count": self.storage.count(database, "archive"),
                "tool_result_count": self.storage.count_tool_results(database),
            }
            if self.context_editing:
                data["context_editing"] = cast(JsonValue, dict(self.context_editing))
            if self.pending_resume_context:
                data["pending_resume_context"] = cast(JsonValue, dict(self.pending_resume_context))
            if self.resume_note:
                data["resume_note"] = self.resume_note
            committed_graph = graph_checkpoint if graph_checkpoint is not None else self.graph_checkpoint
            if committed_graph:
                data["graph_checkpoint"] = committed_graph
            serialized = json.dumps(data, ensure_ascii=False, indent=2)
            temp_path: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=target.parent,
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as temp_file:
                    temp_path = Path(temp_file.name)
                    temp_file.write(serialized)
                    temp_file.flush()
                    os.fsync(temp_file.fileno())
                replace_checkpoint(temp_path, target, lock=checkpoint_lock(target))
            except OSError:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            self.checkpoint_generation = generation
            self.graph_checkpoint = committed_graph
            self._committed_timeline = max(self._committed_timeline, self._round)
            self._checkpoint_loaded = True
            return True
        except (OSError, TypeError, ValueError) as exc:
            self.last_save_error = exc
            return False

    @override
    def load(self, path: Optional[str | Path]) -> bool:
        """Deserialize conversation history from a JSON file.

        Existing in-memory state is replaced only after the complete payload
        validates; read or parse failures leave retained state untouched.

        Args:
            path: Source file path.

        Returns:
            ``True`` on success, ``False`` on read / parse failure.
        """
        if not path:
            return False

        try:
            target = Path(path)
            with checkpoint_lock(target):
                if not target.exists() and target.with_suffix(target.suffix+'.sqlite3').exists():
                    store=DurableContextStore(target.with_suffix(target.suffix+'.sqlite3'))
                    head=store.head()
                    return self._load_durable(target,{'format':'angelus.context','format_version':1,'storage':'sqlite','database':store.database.name,'context_id':head.context_id})
                raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, sqlite3.Error, ValueError):
            return False

        try:
            if not isinstance(raw, dict):
                raise ValueError("checkpoint must be an object")
            pointer = cast(JsonObject, raw)
            if is_durable_pointer(pointer):
                return self._load_durable(target,pointer)
            if not is_sqlite_context_pointer(pointer):
                raise ValueError("checkpoint is not a linear context pointer")
            compress_threshold = pointer.get("compress_threshold")
            if not isinstance(compress_threshold, int) or isinstance(compress_threshold, bool):
                raise ValueError("compress_threshold must be an integer")
            saved_round = pointer.get("round")
            if not isinstance(saved_round, int) or isinstance(saved_round, bool):
                raise ValueError("round must be an integer")
            database_name = pointer.get("database")
            if not isinstance(database_name, str):
                raise ValueError("checkpoint database must be a string")
            database = target.with_name(database_name)
            abstract_raw = pointer.get("abstract")
            abstract: ContextSummaryItem | None
            if abstract_raw is None:
                abstract = None
            else:
                if not isinstance(abstract_raw, dict):
                    raise ValueError("abstract must be an object or null")
                decoded = context_item_from_dict(cast(JsonObject, abstract_raw))
                if decoded.kind != "summary":
                    raise ValueError("abstract must be a summary item")
                abstract = cast(ContextSummaryItem, decoded)

            page = self.storage.read_page(target)
            messages = [context_item_from_dict(row) for row in page.rows]
            result_ids = [
                call.result_id.value
                for item in messages
                if item.kind == "assistant"
                for call in cast(AssistantContextItem, item).tool_calls
                if call.result_id is not None
            ]
            stored = self.storage.read_tool_results(database, result_ids)
            tool_results: dict[str, ToolResultRecord] = {}
            for result_id, payload in stored:
                decoded_payload = json.loads(payload)
                if not isinstance(decoded_payload, dict):
                    raise ValueError("tool result payload must be an object")
                record = tool_result_from_dict(cast(JsonObject, decoded_payload))
                tool_results[result_id] = record
            if set(result_ids) != set(tool_results):
                # A dangling reference is a corrupt checkpoint, never an
                # empty result the model could mistake for real output.
                return False

            restored_timelines = [item.timeline for item in messages]
            if abstract is not None:
                restored_timelines.append(abstract.timeline)
            restored_round = max([saved_round, *restored_timelines], default=0)
            message_high_water = self.storage.max_timeline(database, "messages")
            archive_high_water = self.storage.max_timeline(database, "archive")
            generation = pointer.get("checkpoint_generation")
            if generation is not None and not isinstance(generation, str):
                raise ValueError("checkpoint_generation must be a string")
            graph_checkpoint = pointer.get("graph_checkpoint")
            if graph_checkpoint is not None and not isinstance(graph_checkpoint, str):
                raise ValueError("graph_checkpoint must be a string")
            pending_resume_context = pointer.get("pending_resume_context")
            if pending_resume_context is not None and not isinstance(pending_resume_context, dict):
                raise ValueError("pending_resume_context must be an object")
            resume_note = pointer.get("resume_note")
            if resume_note is not None and not isinstance(resume_note, str):
                raise ValueError("resume_note must be a string")
            editing = pointer.get("context_editing")
            if editing is None:
                editing = {}
            if not isinstance(editing, dict):
                raise ValueError("context_editing must be an object")

            # Commit parsed state only after every field validates. A corrupt
            # checkpoint therefore cannot erase a retained Agent's memory.
            self._legacy_format = True
            self._checkpoint_path = target
            self.compress_threshold = compress_threshold
            self.abstract = abstract
            self.messages = messages
            self.archive = []
            self.tool_results = tool_results
            self._persisted_result_ids = set(tool_results)
            self._round = restored_round
            self.checkpoint_generation = generation
            self.graph_checkpoint = graph_checkpoint
            self.context_editing = dict(editing)
            self.pending_resume_context = dict(pending_resume_context) if pending_resume_context else None
            self.resume_note = resume_note
            self._storage_message_high_water = message_high_water
            self._storage_archive_high_water = archive_high_water
            self._committed_timeline = max(restored_round, message_high_water)
            self._checkpoint_loaded = True
            # The resume prompt is derived state, never persisted.
            self._pending_resume = False
            return True
        except (OSError, sqlite3.Error, TypeError, KeyError, ValueError):
            return False

    def committed_graph_checkpoint(self, path: str | Path) -> str | None:
        """Return the graph generation the on-disk checkpoint head references.

        The graph handler deletes superseded graph generations after a commit,
        so it needs the reachable generation as the checkpoint actually stores
        it. Generation names carry a random ``uuid4`` suffix and therefore no
        ordering, and this handler's own ``graph_checkpoint`` is only what this
        thread last committed, so neither can decide what is stale. For a
        durable checkpoint the SQLite head owns the reference (the pointer JSON
        is a mirror written after it); a legacy pointer JSON is its own
        authority.

        Args:
            path: Checkpoint pointer path whose committed graph is requested.

        Returns:
            The committed graph filename, or ``None`` when the checkpoint does
            not reference one.

        Raises:
            OSError, ValueError, sqlite3.Error: When the checkpoint or its
                database cannot be read, so the caller can skip a destructive
                cleanup instead of guessing.
        """
        metadata = read_context_metadata(Path(path))
        graph = metadata.get("graph_checkpoint")
        return graph if isinstance(graph, str) else None

    def bind_checkpoint(self, path, *, checkpoint_writer=None):
        """Bind persistence before automatic compaction can run on the first turn."""
        self._checkpoint_path = Path(path) if path else None
        self._checkpoint_writer = checkpoint_writer

    def _write_boundary(self):
        if self._checkpoint_path is None:return
        writer=self._checkpoint_writer or self.save
        if not writer(self._checkpoint_path):
            raise RuntimeError(f"cannot commit context checkpoint: {self.last_save_error}")

    def _load_durable(self, target, pointer):
        store=DurableContextStore.from_pointer(target,pointer)
        head,raw_summary,rows,results,archive_max=store.load_snapshot()
        messages=[context_item_from_dict(row) for row in rows]
        abstract=context_item_from_dict(raw_summary) if raw_summary else None
        decoded_results={identity:tool_result_from_dict(row) for identity,row in results.items()}
        self.compress_threshold=head.compress_threshold
        self.messages=messages;self.abstract=abstract;self.archive=[]
        self.tool_results=decoded_results;self._persisted_result_ids=set(decoded_results)
        self._round=head.round;self._revision=head.revision;self._context_id=head.context_id
        self._handler_id=head.handler_id;self._durable=store;self._checkpoint_path=target;self._legacy_format=False
        self.checkpoint_generation=head.checkpoint_generation
        self.graph_checkpoint=head.handler_state.get('graph_checkpoint')
        self.context_editing=dict(head.handler_state.get('context_editing',{}))
        pending=head.handler_state.get('pending_resume_context')
        note=head.handler_state.get('resume_note')
        self.pending_resume_context=dict(pending) if isinstance(pending,dict) else None
        self.resume_note=note if isinstance(note,str) else None
        self._storage_message_high_water=max((item.timeline for item in messages),default=0)
        self._committed_timeline=max(head.round, self._storage_message_high_water)
        self._checkpoint_loaded=True
        self._storage_archive_high_water=archive_max;self._pending_resume=bool(abstract and not messages)
        self._pending_compaction=None
        return True

    def _save_durable(self, target, *, checkpoint_generation=None, graph_checkpoint=None, replace_active=False):
        try:
            self.last_save_error=None
            if target.exists() and self._durable is None:
                raise ValueError('load the existing context before saving; automatic format conversion is disabled')
            if self._durable is not None and self._durable.database.resolve()!=target.with_suffix(target.suffix+'.sqlite3').resolve():
                raise ValueError('saving a loaded context to a different database requires an explicit export')
            store=self._durable or DurableContextStore(target.with_suffix(target.suffix+'.sqlite3'))
            identity=self._context_id or uuid.uuid4().hex
            generation=checkpoint_generation or uuid.uuid4().hex
            messages=[item for item in self.messages if replace_active or item.timeline>self._storage_message_high_water]
            archived=[item for item in self.archive if item.timeline>self._storage_archive_high_water]
            results=[record for identity,record in self.tool_results.items() if identity not in self._persisted_result_ids or replace_active]
            state={'context_editing':dict(self.context_editing)}
            if self.pending_resume_context:
                state['pending_resume_context']=dict(self.pending_resume_context)
            if self.resume_note:
                state['resume_note']=self.resume_note
            graph=graph_checkpoint if graph_checkpoint is not None else self.graph_checkpoint
            if graph:state['graph_checkpoint']=graph
            head=store.save_context(expected_revision=self._revision,context_id=identity,generation=generation,
                handler_id=self._handler_id,round=self._round,threshold=self.compress_threshold,
                summary=context_item_to_dict(self.abstract) if self.abstract else None,
                messages=[(item.timeline,json.dumps(context_item_to_dict(item),ensure_ascii=False)) for item in messages],
                archive=[(item.timeline,json.dumps(context_item_to_dict(item),ensure_ascii=False)) for item in archived],
                results=[(item.result_id.value,json.dumps(tool_result_to_dict(item),ensure_ascii=False)) for item in results],
                handler_state=state,compaction_id=self._pending_compaction,replace_active=replace_active,new_compaction=self._starting_compaction)
            self._durable=store;self._context_id=head.context_id;self._revision=head.revision
            self.checkpoint_generation=head.checkpoint_generation;self.graph_checkpoint=graph
            self._checkpoint_path=target;self._pending_compaction=None
            self._storage_message_high_water=max([self._storage_message_high_water,*[item.timeline for item in messages]])
            self._storage_archive_high_water=max([self._storage_archive_high_water,*[item.timeline for item in archived]])
            self._persisted_result_ids.update(item.result_id.value for item in results)
            self._committed_timeline = max(self._committed_timeline, self._round)
            self._checkpoint_loaded = True
            pointer={'format':'angelus.context','format_version':1,'storage':'sqlite','database':store.database.name,
                'context_id':head.context_id,'checkpoint_generation':head.checkpoint_generation,
                'current_summary_id':head.current_summary_id,'last_compaction_id':head.last_compaction_id}
            temp_path=None
            try:
                target.parent.mkdir(parents=True,exist_ok=True)
                with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=target.parent,delete=False) as handle:
                    temp_path=Path(handle.name);json.dump(pointer,handle,ensure_ascii=False,indent=2);handle.flush();os.fsync(handle.fileno())
                replace_checkpoint(temp_path,target,lock=checkpoint_lock(target));self.last_mirror_error=None
            except OSError as error:
                if temp_path:temp_path.unlink(missing_ok=True)
                self.last_mirror_error=error
                if not target.exists():raise
            return True
        except (OSError,sqlite3.Error,ValueError,TypeError) as error:
            self.last_save_error=error;return False

    def activate_edit(self, items, results, summary, metadata):
        """Commit replacement messages, tool results, edited summary and head together."""
        if self._durable is None:raise ValueError('durable context is not loaded')
        previous=(self.abstract,self.messages,dict(self.tool_results),self._round,dict(self.context_editing))
        maximum=max(self._round,self.storage.max_timeline(self._durable.database,'messages'),self.storage.max_timeline(self._durable.database,'archive'))+1
        if summary is not None and summary!=self.abstract:summary=replace(summary,item_id=ContextItemId.new())
        self.abstract=summary;self.messages=[replace(item,timeline=maximum+index) for index,item in enumerate(items)]
        self.tool_results.update({record.result_id.value:record for record in results})
        self._round=self.messages[-1].timeline if self.messages else maximum
        self.context_editing=dict(metadata)
        if not self._save_durable(self._checkpoint_path,replace_active=True):
            self.abstract,self.messages,self.tool_results,self._round,self.context_editing=previous
            raise ValueError(f'edited context could not be committed: {self.last_save_error}')

    def _save_sqlite_rows(self, database: Path) -> None:
        """Append changed context rows in one SQLite transaction.

        New items, newly archived items and their referenced tool results
        commit together, so a stored ``result_id`` can never be observed
        without the result it points at.

        Args:
            database: Durable sidecar database for this context pointer.

        Returns:
            ``None`` after the transaction commits.
        """
        new_messages = [item for item in self.messages if item.timeline > self._storage_message_high_water]
        new_archive = [item for item in self.archive if item.timeline > self._storage_archive_high_water]
        new_results = [
            record
            for result_id, record in self.tool_results.items()
            if result_id not in self._persisted_result_ids
        ]
        self.storage.append_rows(
            database,
            [(item.timeline, json.dumps(context_item_to_dict(item), ensure_ascii=False)) for item in new_messages],
            [(item.timeline, json.dumps(context_item_to_dict(item), ensure_ascii=False)) for item in new_archive],
            [(record.result_id.value, json.dumps(tool_result_to_dict(record), ensure_ascii=False)) for record in new_results],
        )
        if new_messages:
            self._storage_message_high_water = max(self._storage_message_high_water, max(item.timeline for item in new_messages))
        if new_archive:
            self._storage_archive_high_water = max(self._storage_archive_high_water, max(item.timeline for item in new_archive))
        self._persisted_result_ids.update(record.result_id.value for record in new_results)

    def replace_active_context(
        self,
        messages: list[JsonObject],
        *,
        database: Path,
        context_editing: Dict[str, object] | None = None,
    ) -> int:
        """Replace the active transcript and its durable rows atomically.

        Context editing rewrites the whole active window instead of appending.
        Renumbered timelines start above the archived and persisted high-water
        marks so an edited transcript can never collide with compaction
        history, and the in-memory handler is left consistent with the rows
        that were just written. Item identities are preserved across the
        renumbering; tool results are not touched.

        Args:
            messages: Serialized active entries in the new display order.
            database: Durable sidecar database for this context pointer.
            context_editing: Optional editing metadata to record on the
                handler; ``None`` keeps the current value.

        Returns:
            The new timeline high-water mark.
        """
        archive_max = self.storage.max_timeline(database, "archive")
        message_max = self.storage.max_timeline(database, "messages")
        start = max(archive_max, message_max, self._round) + 1
        normalized: list[ContextItem] = []
        for offset, payload in enumerate(messages):
            item = context_item_from_dict(payload)
            normalized.append(replace(item, timeline=start + offset))
        self.storage.replace_active(
            database,
            [
                (item.timeline, json.dumps(context_item_to_dict(item), ensure_ascii=False))
                for item in normalized
            ],
        )
        self.messages = normalized
        self._round = normalized[-1].timeline if normalized else start
        self._storage_message_high_water = self._round
        if context_editing is not None:
            self.context_editing = dict(context_editing)
        return self._round
