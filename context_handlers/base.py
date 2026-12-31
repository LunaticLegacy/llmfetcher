from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Sequence, TYPE_CHECKING
from pathlib import Path
import os
import time

from ..llm_types import AssistantTurnInput, RequestMessage, TokenUsage, ToolResultInput
from ..lock_pool import LockPool, PooledLock
from ..multimodal import UserMessage
from .composer import (
    ContextBlock,
    ContextBlockSource,
    ContextPosition,
    ContextSnapshot,
)
from .placement import ToolResultPlacement

TOOL_RESULT_OMITTED_PLACEHOLDER = (
    "[Earlier tool result omitted from the active context. "
    "Use the stored artifact reference or artifact_read if needed.]"
)

if TYPE_CHECKING:
    from ..execution.control import ExecutionController
    from ..graph_memory.projection import ContextGraphProjection


# Bounded pool of per-checkpoint writer locks.  An idle checkpoint path is
# evicted once the pool exceeds its limit; a path whose lock is held or awaited
# never is, so one database can never be written under two different locks.
_CHECKPOINT_LOCKS = LockPool("context_handlers.checkpoint_locks")


def checkpoint_lock_key(path: str | Path) -> str:
    """Return the canonical pool key shared by every writer of one checkpoint.

    The key is the resolved path, so ``context.json``, ``./context.json`` and
    any symlink to the same database all name the same lock. Without this
    normalization one database could be guarded by two different RLocks and
    the process-local writer serialization would silently stop working while
    only ``BEGIN IMMEDIATE`` remained.

    Args:
        path: Path of a checkpoint pointer or of its SQLite sidecar.

    Returns:
        The resolved path string used as the ``_CHECKPOINT_LOCKS`` key.
    """
    return str(Path(path).resolve())


def checkpoint_lock(path: str | Path) -> PooledLock:
    """Return the handle for the process-local lock of one checkpoint's writers.

    Args:
        path: Checkpoint pointer or its SQLite sidecar; the resolved path is the
            pool key, so every spelling of one database shares one lock.

    Returns:
        A handle for the key's reentrant lock.  The handle proxies the
        underlying ``threading.RLock`` and pins its pool entry only while a
        thread holds or awaits it, so a cached handle never keeps an entry alive
        and eviction can never leave two locks in use for one checkpoint.  The
        lock is never released between the files of one checkpoint commit; see
        :func:`_backoff`.
    """
    return _CHECKPOINT_LOCKS.borrow(checkpoint_lock_key(path))


_REPLACE_ATTEMPTS = 5
_REPLACE_DELAY = 0.05


def _backoff(delay: float) -> None:
    """Wait ``delay`` seconds before the next rename attempt.

    The wait deliberately keeps the checkpoint lock held. Releasing it -- even
    through ``PooledLock._release_save``, which drops every reentrant level of
    the key's mutex at once -- splits the checkpoint commit in half: a graph
    checkpoint writes an immutable graph generation, commits the database head
    and only then publishes the pointer that references it, so a window in the
    middle lets a second writer commit a newer generation, and the resumed
    rename then publishes the older pointer over the newer one. The bounded
    sleep (~0.75s in total) is the price of keeping that commit atomic.

    Args:
        delay: Seconds to wait before the next rename attempt.
    """
    if delay > 0:
        time.sleep(delay)


def replace_checkpoint(
    temporary: str | Path,
    target: str | Path,
    *,
    lock: "PooledLock | None" = None,
) -> None:
    """Publish ``temporary`` as ``target``, absorbing a transient Windows denial.

    Windows refuses a rename onto a destination that any handle still holds
    open without delete sharing -- including a plain ``read_text`` from another
    thread -- and a scanner can hold the freshly written temporary file for a
    few milliseconds. Rename with a bounded, growing retry and re-raise the
    last denial, so a persistent failure still reaches ``last_save_error``
    instead of being reported as success.

    The rename is the commit point of a checkpoint that can span several files,
    so the bounded retry waits while the caller still holds
    ``checkpoint_lock(target)`` instead of releasing it; see :func:`_backoff`
    for why the wait must not open a window. Every attempt and every wait
    therefore runs under the lock, so publication stays mutually exclusive with
    readers and with other writers.

    Args:
        temporary: Fully written and fsynced temporary file.
        target: Destination checkpoint path.
        lock: The ``checkpoint_lock`` instance this thread currently holds for
            ``target``, when there is one. It is accepted so the commit path
            states its ownership explicitly; it is never released here.

    Raises:
        PermissionError: When every attempt was denied.
    """
    delay = _REPLACE_DELAY
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            _backoff(delay)
            delay *= 2


class ContextHandler(ABC):
    """Manages conversational state and exposes it as a context source.

    Subclasses decide how context is stored, summarised, or compacted;
    ``build_blocks`` projects that state into semantic blocks. The legacy
    ``build_messages`` method still serialises a complete request for direct
    callers, while ``ContextComposer`` owns cross-source ordering.
    """

    source_id = "context_handler"
    compress_threshold: int = 262144
    tool_result_placement: ToolResultPlacement = ToolResultPlacement.INTERLEAVED

    def __init__(self) -> None:
        """Initialize the base context handler with a usage counter.

        ``extra_usage`` accumulates token usage from internal LLM calls that
        are not part of the main agent round loop (context compaction, graph
        extraction, retrieval seed extraction). ``Agent.run`` merges this
        counter into the agent's reported usage so hidden costs become
        visible.
        """
        self._extra_usage: TokenUsage = TokenUsage()
        # ``save`` remains a boolean compatibility API, but callers need the
        # original OS/serialization failure to diagnose a rejected checkpoint.
        # This is transient diagnostic state and is never persisted alongside
        # conversation content.
        self.last_save_error: Exception | None = None
        self._composer_source_build = False
        self.tool_result_context_limit = 0
        self._linear_handler: ContextHandler | None = None

    @property
    def linear(self) -> "ContextHandler":
        """Return the linear context surface owned by this handler."""
        return self._linear_handler or self

    @linear.setter
    def linear(self, value: "ContextHandler") -> None:
        self._linear_handler = value

    def graph_projection(self) -> "ContextGraphProjection":
        """Return this handler's long-term entity graph for inspection.

        Only the graph handler owns an entity graph. Every other handler
        answers with an explicit empty projection, so a reader never has to
        guess whether a ``store`` member exists.

        Returns:
            A projection whose ``available`` flag is ``False`` by default.
        """
        # Imported lazily: graph_memory imports this module, so a module-level
        # import here would close the cycle.
        from ..graph_memory.projection import ContextGraphProjection

        return ContextGraphProjection.empty()

    def limit_tool_result_messages(
        self,
        messages: List[RequestMessage],
    ) -> List[RequestMessage]:
        """Replace older tool results for the active model request only.

        Durable context remains untouched; this projection is applied after
        the handler and plugin providers have produced request messages.
        """
        limit = int(self.tool_result_context_limit or 0)
        if limit <= 0:
            return messages
        tool_indexes = [
            index for index, message in enumerate(messages)
            if message.role == "tool" and message.tool_call_id is not None
        ]
        keep = set(tool_indexes[-limit:])
        return [
            message if index in keep or index not in tool_indexes else RequestMessage(
                role="tool",
                content=TOOL_RESULT_OMITTED_PLACEHOLDER,
                tool_call_id=message.tool_call_id,
            )
            for index, message in enumerate(messages)
        ]

    def block_source_catalog(self) -> tuple[ContextBlockSource, ...]:
        """Declare the block sources this handler can emit.

        The base implementation emits one block per message under
        ``source_id``, so that identity is the whole catalog. Handlers that
        split their state into several sources override this.

        Returns:
            Declared sources in emission order.
        """
        return (ContextBlockSource(self.source_id, ContextPosition.PREVIOUS),)

    def build_blocks(self, snapshot: ContextSnapshot) -> list[ContextBlock]:
        """Expose durable handler state as a Composer-owned context source.

        The legacy ``build_messages`` method remains the serialization
        implementation, while the Composer controls where these messages
        appear relative to other sources.
        """
        previous = self._composer_source_build
        self._composer_source_build = True
        try:
            messages = self.build_messages(system_prompt=None)
        finally:
            self._composer_source_build = previous
        return [
            ContextBlock(
                role=message.role,
                content=message.content or "",
                source=self.source_id,
                position=ContextPosition.PREVIOUS,
                message=message,
            )
            for message in messages
        ]

    @property
    def extra_usage(self) -> TokenUsage:
        """Token usage accumulated by internal (non-round) LLM calls.

        Subclasses that aggregate usage from multiple internal components
        (e.g. graph builder + retriever + linear compaction) may override
        this property.
        """
        return self._extra_usage

    def record_usage(self, usage: Optional[TokenUsage]) -> None:
        """Accumulate one internal LLM call's usage into ``extra_usage``.

        Args:
            usage: Token usage from an internal (non-round) LLM call, or
                ``None`` when the call provided no usage.
        """
        if usage is None:
            return
        self._extra_usage.input_tokens += usage.input_tokens or 0
        self._extra_usage.output_tokens += usage.output_tokens or 0
        self._extra_usage.total_tokens += usage.total_tokens or 0
        self._extra_usage.cached_tokens += usage.cached_tokens or 0
        self._extra_usage.reasoning_tokens += usage.reasoning_tokens or 0

    def compact(
        self,
        *,
        controller: "ExecutionController | None" = None,
        keep_recent: "int | None" = None,
    ) -> bool:
        """Compact this handler through its linear context implementation.

        Composed handlers may override this hook to flush their own indexes
        after the linear compaction succeeds. Keeping the operation on the
        context-handler interface lets automatic and manual compaction share
        the same implementation and cancellation contract.

        Args:
            controller: Optional cancellation source for the compaction call.
            keep_recent: Number of newest active entries to keep verbatim
                instead of summarising them; ``None`` uses the handler's
                configured default and ``0`` summarises the whole active
                transcript.
        """
        linear = self.linear
        if linear is self:
            raise NotImplementedError("context handler does not support compaction")
        return bool(linear.compact(controller=controller, keep_recent=keep_recent))

    def _init_session_state(self) -> None:
        """Reset transient composed-handler state when no reset is needed."""
        return None

    def set_compaction_event_hook(self, hook: object) -> None:
        """Install a compaction event hook when the handler supports one."""
        return None

    def drain_usage_records(self) -> list[object]:
        """Return internal usage records accumulated by this handler."""
        return []

    def apply_pending_branch_commands(self) -> list[dict[str, str]]:
        """Apply pending branch commands when the handler supports them."""
        return []

    @abstractmethod
    def add_user_message(
        self,
        message: "str | UserMessage",
    ) -> None:
        """
        Append an User input to conversation history.

        Args:
            message: The original user input. Either plain text or a
                :class:`~llmfetcher.multimodal.UserMessage` carrying image
                references; implementations preserve references when present.
        """

    @abstractmethod
    def add_assistant_message(
        self,
        turn: AssistantTurnInput,
        tool_results: Sequence[ToolResultInput] = (),
        *,
        controller: "ExecutionController | None" = None,
    ) -> None:
        """Record one completed assistant turn into the conversation history.

        Args:
            turn: The output produced by the LLM, including its tool calls,
                token usage and timing.
            tool_results: Completed results for the calls this turn made.
                A result whose ``call_id`` answers no call in *turn* is
                rejected rather than silently discarded.
            controller: Optional cancellation source for any compaction this
                turn may trigger.
        """

    @abstractmethod
    def build_messages(
        self,
        *,
        system_prompt: str | None = None,
    ) -> List[RequestMessage]:
        """Build context messages for an LLM request.

        Return the complete provider-neutral request context. Context
        handlers own semantic message composition, including the optional
        system prompt and memory projection.
        The caller is responsible only for provider transport and wire
        adaptation after this semantic projection is returned.

        Returns:
            A complete provider-neutral request message sequence.
        """

    def describe_request_messages(
        self,
        messages: List[RequestMessage],
    ) -> list[dict[str, Any]]:
        """Describe the origin of messages in a request preview.

        The message payload remains the exact provider-neutral request. This
        companion projection gives hosts a stable way to explain which part
        came from a context handler without changing provider wire data.
        """
        result: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            if message.role == "system":
                source = "system_prompt"
            elif index == len(messages) - 1 and message.role == "user" and not message.content:
                source = "hypothetical_input"
            else:
                source = f"{self.__class__.__name__}:context"
            result.append({
                "index": index,
                "role": message.role,
                "source": source,
                "persisted": source.endswith(":context"),
            })
        return result

    @abstractmethod
    def save(self, path: str | Path) -> bool:
        """
        Save context from disk.

        Args:
            path: The path of saving the file.

        Returns:
            A boolean for indicate whether successfully saved or not.
        """

    @abstractmethod
    def load(self, path: str | Path) -> bool:
        """
        Load context from disk.

        Args:
            path: Path to file.

        Returns:
            A boolean for indicate whether successfully loaded or not.
        """

    @abstractmethod
    def clear_context(self) -> bool:
        """
        Clear context.
        
        Returns:
            A boolean for indicate whether successfully clear or not.
        """

