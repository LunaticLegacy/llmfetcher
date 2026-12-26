from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Generic, TypeVar

from .execution import ExecutionController, bind_execution_controller

_Result = TypeVar("_Result")
ToolHandler = Callable[..., object]


class ToolBatchCancelled(RuntimeError):
    """Signal that force-stop abandoned the active tool batch.

    The batch owner still receives a status snapshot so already-confirmed
    results survive cancellation and unconfirmed side effects stay visible.
    ``executions`` maps each original batch index to its completed
    :class:`ToolExecution`, while ``statuses`` uses ``completed``, ``failed``,
    ``running`` (started but unconfirmed) or ``not_started``.
    """

    def __init__(
        self,
        message: str,
        *,
        executions: Mapping[int, "ToolExecution[object]"] | None = None,
        statuses: Sequence[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.executions = dict(executions or {})
        self.statuses = list(statuses or ())

    def execution(self, index: int) -> "ToolExecution[object] | None":
        """Return one confirmed execution record by original batch index."""
        return self.executions.get(index)

    def status(self, index: int) -> str:
        """Return one batch item status, defaulting to ``not_started``."""
        if 0 <= index < len(self.statuses):
            return self.statuses[index]
        return "not_started"


@dataclass
class ToolExecution(Generic[_Result]):
    """One tool handler execution: its result and wall-clock duration.

    Attributes:
        result: Handler return value, or the ``Exception`` instance raised
            by the handler (never propagated).
        duration_ms: Wall-clock time spent in the handler, in milliseconds.
    """

    result: _Result | Exception
    duration_ms: int


class ToolExecutor:
    """Execute tool handlers in parallel using a thread pool.

    All tools in this system are I/O-bound (HTTP requests, subprocess,
    file I/O) — the GIL is released during the actual I/O wait, so
    ``ThreadPoolExecutor`` provides effective parallelism without the
    complexity of sub-interpreters.

    Benefits over sub-interpreters:
    - ``KeyboardInterrupt`` propagates correctly (Ctrl+C works).
    - Closures and lambdas work without fallback.
    - No pickle/serialisation boundary.
    - Full Python version compatibility.

    Single tools run in the calling thread.  Batches are dispatched across
    the thread pool.
    """

    def __init__(
        self,
        max_concurrency: int = 3,
    ) -> None:
        self._max_concurrency = max(max_concurrency, 1)

    # ------------------------------------------------------------------
    # Single execution
    # ------------------------------------------------------------------

    def execute(
        self,
        handler: Callable[..., _Result],
        arguments: Mapping[str, object],
    ) -> _Result:
        """Run a single tool handler in the calling thread."""
        return handler(**arguments)

    def execute_timed(
        self,
        handler: Callable[..., _Result],
        arguments: Mapping[str, object],
    ) -> ToolExecution[_Result]:
        """Run a single tool handler in the calling thread with timing.

        Unlike :meth:`execute`, exceptions are caught and stored in the
        returned record's ``result`` so callers can pair the failure with its
        duration without a try/except around the call.

        Args:
            handler: Tool callable to invoke.
            arguments: Keyword arguments passed to *handler*.

        Returns:
            A :class:`ToolExecution` record with the handler's result (or the
            raised ``Exception``) and its wall-clock duration in milliseconds.
        """
        started_at = time.perf_counter()
        result: _Result | Exception
        try:
            result = handler(**arguments)
        except Exception as exc:
            result = exc
        duration_ms = round((time.perf_counter() - started_at) * 1000)
        return ToolExecution[_Result](result=result, duration_ms=duration_ms)

    # ------------------------------------------------------------------
    # Batch (parallel) execution
    # ------------------------------------------------------------------

    def execute_batch(
        self,
        handlers: Sequence[ToolHandler | None],
        arguments_list: Sequence[Mapping[str, object]],
        controller: ExecutionController | None = None,
    ) -> list[object]:
        """Execute tool handlers in parallel using a thread pool.

        Results are returned in the same order as the input lists.
        Handlers that are ``None`` are skipped (result remains ``None``).
        Exceptions raised by a handler are caught and stored in the
        results list as ``Exception`` instances.

        Args:
            handlers:
                List of callables (or ``None``), one per batch item.
            arguments_list:
                List of argument dicts, one per batch item.  Must be
                the same length as *handlers*.

        Returns:
            Results in the same order as inputs.
        """
        return [
            execution.result
            for execution in self.execute_batch_timed(
                handlers,
                arguments_list,
                controller=controller,
            )
        ]

    def execute_batch_timed(
        self,
        handlers: Sequence[ToolHandler | None],
        arguments_list: Sequence[Mapping[str, object]],
        controller: ExecutionController | None = None,
    ) -> list[ToolExecution[object]]:
        """Execute tool handlers in parallel, measuring each one's duration.

        Results are returned in the same order as the input lists, wrapped in
        :class:`ToolExecution` records that also carry each handler's
        wall-clock time.  Handlers that are ``None`` are skipped (result stays
        ``None`` with a zero duration).  Exceptions raised by a handler are
        caught and stored in the record's ``result`` as ``Exception``
        instances.

        Args:
            handlers:
                List of callables (or ``None``), one per batch item.
            arguments_list:
                List of argument dicts, one per batch item.  Must be
                the same length as *handlers*.

        Returns:
            :class:`ToolExecution` records in the same order as the inputs.
        """
        n = len(handlers)
        if n == 0:
            return []

        results: list[object] = [None] * n
        durations: list[int] = [0] * n
        statuses: list[str] = ["not_started"] * n
        started_indexes: set[int] = set()
        lock = threading.Lock()

        if controller is not None and controller.force_stopped.is_set():
            raise ToolBatchCancelled(
                "Tool batch cancelled by force-stop", statuses=statuses,
            )

        executor = ThreadPoolExecutor(max_workers=self._max_concurrency)
        futures: list[Future[None]] = []
        force_cancelled = False
        try:

            for idx in range(n):
                if controller is not None and controller.force_stopped.is_set():
                    force_cancelled = True
                    break
                fn = handlers[idx]
                if fn is None:
                    continue

                def submit_one(
                    i: int,
                    handler: ToolHandler,
                    kwargs: Mapping[str, object],
                ) -> None:
                    # Record actual execution start; a queued future cancelled
                    # before the worker runs must remain provably not_started.
                    with lock:
                        started_indexes.add(i)
                    started_at = time.perf_counter()
                    try:
                        with bind_execution_controller(controller):
                            result = handler(**kwargs)
                    except Exception as exc:
                        result = exc
                    duration_ms = round((time.perf_counter() - started_at) * 1000)
                    with lock:
                        results[i] = result
                        durations[i] = duration_ms
                        statuses[i] = "failed" if isinstance(result, Exception) else "completed"

                futures.append(
                    executor.submit(submit_one, idx, fn, arguments_list[idx])
                )

            pending = set(futures)
            while pending and not force_cancelled:
                _, pending = wait(
                    pending,
                    timeout=0.05,
                    return_when=FIRST_COMPLETED,
                )
                force_cancelled = (
                    controller is not None and controller.force_stopped.is_set()
                )

            if force_cancelled:
                for future in pending:
                    future.cancel()
                with lock:
                    confirmed = {
                        i: ToolExecution[object](result=results[i], duration_ms=durations[i])
                        for i in range(n)
                        if statuses[i] in {"completed", "failed"}
                    }
                    snapshot = list(statuses)
                # A future that was cancelled before running remains
                # ``not_started``; an already-running future whose result was
                # never confirmed becomes ``running`` (started, unconfirmed).
                for i in range(n):
                    if snapshot[i] != "not_started":
                        continue
                    if i in started_indexes:
                        snapshot[i] = "running"
                raise ToolBatchCancelled(
                    "Tool batch cancelled by force-stop",
                    executions=confirmed,
                    statuses=snapshot,
                )
        finally:
            executor.shutdown(wait=not force_cancelled, cancel_futures=force_cancelled)

        return [
            ToolExecution[object](result=results[i], duration_ms=durations[i])
            for i in range(n)
        ]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Release resources.  (No-op — threads clean up on exit.)"""
        pass
