# Full Async Migration Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Convert the complete `llmfetcher` runtime from synchronous execution to native asyncio while preserving provider fallback, retries, streaming, cancellation, context durability, and swarm semantics.

**Architecture:** Make asynchronous APIs the canonical public APIs (`LLMFetcher.fetch`, `fetch_stream`, `Agent.run`, context compaction, graph/swarm execution, and tool execution). Provider handlers use native async SDK clients and async iterators where available. Blocking local providers and synchronous user tools are isolated behind `asyncio.to_thread`; no event-loop blocking sleeps or thread-pool orchestration remains in the async path.

**Tech Stack:** Python 3.12+, `asyncio`, OpenAI `AsyncOpenAI`, Anthropic async client, async LiteLLM APIs where supported, `pytest` async tests.

---

## Migration rules

- Do not keep a hidden sync wrapper inside async internals. Every remote call, retry delay, stream consumption, context compaction request, and tool batch must be awaitable.
- Preserve existing result models, fallback ordering, timeout normalization, usage accounting, request snapshots, and force-stop behavior.
- Synchronous user tool handlers remain supported through `asyncio.to_thread`; async handlers are awaited directly.
- `async for` becomes the only streaming contract. Update all test doubles and mocks accordingly.
- Treat the current branch's unrelated parent-project edits as out of scope; modify only the `llmfetcher` submodule and its documentation/tests.

## Task 1: Establish async contracts and test harness

**Files:** `llmfetcher/llm_fetcher.py`, `llmfetcher/fetcher_handlers/base.py`, `llmfetcher/tests/`

1. Add failing contract tests for an async `fetch`, async streaming, cancellation during retry, and concurrent fetches sharing one fetcher.
2. Define handler protocols for `async_create_completion` and `aiter_stream_text` (or equivalent async methods) while keeping provider-neutral normalization synchronous.
3. Add the async test configuration/dependency and update test helpers to use `pytest.mark.asyncio` or `asyncio.run` consistently.
4. Run the focused contract tests and confirm they fail against the synchronous implementation.

## Task 2: Convert provider handlers

**Files:** `fetcher_handlers/openai.py`, `anthropic.py`, `codex.py`, `litellm.py`, `deepseek.py`, `openvino.py`, `onnxruntime.py`, `base.py`

1. Replace OpenAI/Codex clients with `AsyncOpenAI`; replace Anthropic with its async client.
2. Implement async completion creation and async stream iteration for each network provider.
3. Adapt LiteLLM to its async completion entry point; use `asyncio.to_thread` only when the installed integration has no async API.
4. Wrap OpenVINO and ONNX Runtime blocking inference in `asyncio.to_thread` and expose async stream adapters.
5. Make abort/close awaitable where SDK clients expose async close, with a compatibility path for synchronous close methods.
6. Add provider-level fake-client tests for normal responses, streams, usage capture, tool calls, and close behavior.

## Task 3: Convert `LLMFetcher`

**Files:** `llm_fetcher.py`, `tests/test_execution_controller.py`, new `tests/test_async_fetcher.py`

1. Change `fetch` to `async def`; await provider calls and use `await asyncio.sleep` for exponential backoff.
2. Change `fetch_stream` to an async generator; consume provider streams with `async for` while retaining pre-first-delta retry semantics.
3. Make force-stop registration cancel the active asyncio task and close the active provider stream/client without leaking handlers.
4. Preserve backend resolution, timeout classification, tool-name mapping, usage ledger updates, and request callbacks. Support async callbacks by detecting awaitables.
5. Add tests for fallback, retry, partial stream failure, usage capture, cancellation, and concurrent requests.

## Task 4: Convert tool execution and Agent lifecycle

**Files:** `tool_executor.py`, `tool_handler.py`, `agent/core.py`, `agent/control.py`, `tests/`

1. Add `async execute` and `async execute_batch_timed`; await coroutine handlers and run sync handlers via `asyncio.to_thread` with execution-controller context propagation.
2. Convert `Agent.run` and its model-round helper to async; consume `fetch_stream` with `async for`.
3. Preserve lifecycle boundaries, event emission, context checkpoints, tool result ordering, steering, stop-turn, completion requests, and usage accumulation.
4. Replace thread/event cancellation primitives used only by Agent execution with asyncio-compatible events/tasks, retaining thread-safe adapters for host control calls.
5. Add async Agent tests for parallel tools, mixed sync/async tools, stream events, force-stop, steering, and context persistence.

## Task 5: Convert context, retrieval, and graph-memory paths

**Files:** `context_handlers/linear/*`, `context_handlers/sage/*`, `context_handlers/retrieved.py`, `graph_memory/*`, `rag_module*`

1. Convert compaction fetches and classification/retrieval calls to awaitable methods.
2. Make context stream consumption async and preserve compaction checkpoint/rollback behavior.
3. Convert semantic search, graph extraction, TLB workers, and retrieval adapters that invoke the fetcher.
4. Use `asyncio.to_thread` for synchronous filesystem/SQLite work where it would otherwise block the loop.
5. Add tests covering concurrent context writes, compaction, retrieval classification, graph extraction, and cancellation.

## Task 6: Convert Swarm and execution graph

**Files:** `swarm_module/swarm.py`, `swarm_module/execution_graph/graph.py`, `task_bus.py`, related tests

1. Replace `ThreadPoolExecutor` scheduling with asyncio tasks and bounded semaphores while preserving dependency ordering and deterministic output maps.
2. Convert `run`, node execution, split/gather, routers, dynamic workers, and TaskBus waits to async.
3. Keep blocking serialization/file operations off the event loop with `asyncio.to_thread`.
4. Add tests for independent-node concurrency, dependency failure, cancellation, dynamic worker reports, save/load, and graph mutation boundaries.

## Task 7: Update public integrations and documentation

**Files:** `__init__.py`, `cli.py`, `demo/demo.py`, `README.md`, `INDEX.md`, parent integration call sites if required

1. Convert CLI/demo entry points to `asyncio.run` and await Agent/Swarm calls.
2. Update all examples and API tables to show async usage and `async for` streaming.
3. Update package metadata for any async test/runtime dependency changes.
4. Run import/package checks and regenerate symbol indexes only after APIs stabilize.

## Task 8: Verification and cleanup

1. Run the focused async tests after each task.
2. Run the full `llmfetcher` test suite and package import check.
3. Search for remaining synchronous `.fetch(`, `fetch_stream(`, `time.sleep`, `ThreadPoolExecutor`, and un-awaited coroutine paths in runtime code.
4. Run static type checking/linting available in the repository.
5. Review cancellation and resource-close paths for leaked tasks, streams, clients, and executor threads.

