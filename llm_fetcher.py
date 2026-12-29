"""Platform-agnostic LLM dispatcher.

Responsible for backend registration, fallback ordering, retries,
and unified call dispatching. All provider details are delegated to
`fetcher_handlers/` — message adaptation, tool schema conversion, tool call
parsing, streaming event parsing, and response normalisation should not
be reimplemented here.

Message construction from conversation history is handled by
``ContextHandler`` subclasses; ``LLMFetcher`` accepts pre-built message
lists via the ``context`` parameter.
"""

from __future__ import annotations

import asyncio
import time
from math import isfinite
from typing import (
    Generator,
    Any,
    Dict,
    Callable,
    List,
    Optional,
    Protocol,
    Sequence,
    cast,
    runtime_checkable,
)

from .llm_types import (
    LLMBackendConfig,
    LLMOutput,
    LLMError,
    LLMTimeoutError,
    LLMBackendError,
    LLMRequestCancelled,
    JsonObject,
    JsonValue,
    RemoteRequestSnapshot,
    RequestMessage,
    TokenUsage,
)

from .usage_ledger import add_usage
from .multimodal import ImageResolver

from .fetcher_handlers import (
    ToolDefinition,
    LLMBackendHandler,
)

from .context_handlers import ContextHandler, ContextComposer, ContextSnapshot
from .execution import ExecutionController, StopMode


_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "total_tokens",
    "prompt_tokens", "completion_tokens", "cached_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
    "reasoning_tokens",
)


@runtime_checkable
class _ModelDumpable(Protocol):
    """A provider payload that can render itself as a plain mapping."""

    def model_dump(self) -> object: ...


def _json_value(value: object) -> JsonValue | None:
    """Return a JSON value, or ``None`` when the provider value is not JSON."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if isfinite(value) else None
    if isinstance(value, list):
        items: list[JsonValue] = []
        for item in cast("list[object]", value):
            parsed = _json_value(item)
            if parsed is not None:
                items.append(parsed)
        return items
    if isinstance(value, dict):
        return _json_fields(cast("dict[object, object]", value))
    return None


def _json_fields(value: object) -> dict[str, JsonValue]:
    """Project an untrusted provider mapping onto JSON-safe fields."""
    if not isinstance(value, dict):
        return {}
    fields: dict[str, JsonValue] = {}
    for key, item in cast("dict[object, object]", value).items():
        parsed = _json_value(item)
        if isinstance(key, str) and parsed is not None:
            fields[key] = parsed
    return fields


class StreamUsageCapture:
    """Per-call mutable capture of raw provider usage from one stream.

    A single provider stream can report token usage across several chunks:
    OpenAI-compatible endpoints attach it to the final chunk when
    ``stream_options.include_usage`` is requested, while Anthropic reports
    ``input_tokens`` in ``message_start`` and ``output_tokens`` in
    ``message_delta``.  This holder merges the raw numeric fields so the
    fetcher can normalize them exactly once after the stream completes.

    It is deliberately per-call and never stored on a shared handler, so
    concurrent Agents sharing one :class:`LLMFetcher` cannot observe each
    other's streaming usage.
    """

    __slots__ = ("_fields",)

    def __init__(self) -> None:
        self._fields: dict[str, JsonValue] = {}

    def merge(self, raw_usage: object) -> None:
        """Merge one raw usage payload (dict or provider object)."""
        if raw_usage is None:
            return
        if isinstance(raw_usage, dict):
            fields = _json_fields(cast("dict[object, object]", raw_usage))
        elif isinstance(raw_usage, _ModelDumpable):
            fields = _json_fields(raw_usage.model_dump())
        else:
            attributes: dict[str, object]
            try:
                attributes = vars(raw_usage)
            except TypeError:
                attributes = {}
            fields = {
                name: parsed
                for name in _USAGE_FIELDS
                if (parsed := _json_value(attributes.get(name))) is not None
            }
        for key, value in fields.items():
            self._fields[key] = value

    @property
    def raw(self) -> dict[str, JsonValue] | None:
        """Return the merged raw usage mapping, or ``None`` when absent."""
        return dict(self._fields) if self._fields else None


class RequestObservationError(RuntimeError):
    """A required durable observation failed; do not retry provider I/O."""


class LLMFetcher:
    """Route chat requests across one or more configured LLM backends.

    Each backend is backed by an ``LLMBackendHandler`` subclass that adapts
    provider-specific wire formats.  Backends are tried in registration order
    unless a ``default_backend`` is given (which is promoted to the front).

    Example::

        fetcher = LLMFetcher(
            backends=[
                LLMBackendConfig(name="primary", provider="openai", ...),
                LLMBackendConfig(name="fallback", provider="anthropic", ...),
            ],
            default_backend="primary",
        )
        output = await fetcher.fetch("Hello")
    """

    @staticmethod
    def list_models(provider: str, api_key: str = "", api_url: str = "",
                    models_url: str = "", timeout: float = 10):
        """Discover remote model IDs without constructing an Agent or backend."""
        from .model_discovery import list_models
        return list_models(provider, api_key, api_url, models_url, timeout)

    @staticmethod
    def list_available_backend_providers() -> tuple[str, ...]:
        """Return all provider names supported by registered handlers, sorted.

        Returns:
            A tuple of unique provider name strings, alphabetically sorted.
            Each name corresponds to a value accepted by
            ``LLMBackendConfig.provider``.
        """
        provider_names: set[str] = set()
        for handler_cls in LLMBackendHandler._iter_descendants():
            provider_names.update(handler_cls.provider_names)
        return tuple(sorted(provider_names))

    def __init__(
        self,
        backends: Optional[Sequence[LLMBackendConfig]] = None,
        default_backend: Optional[str] = None,
        image_resolver: ImageResolver | None = None,
    ) -> None:
        """Initialise the multi-backend dispatcher.

        Args:
            backends:
                One or more backend configurations.  Backends are registered
                in the order they appear and tried in that same order during
                fallback.
            default_backend:
                Name of the backend to use when no explicit ``backend_name``
                is passed to ``fetch`` / ``fetch_stream``.  If given, this
                backend is also moved to the front of the fallback chain.
                When ``None``, the first entry in ``backends`` is used as the
                default.

        Raises:
            ValueError:
                If ``backends`` is empty or ``None``, or if
                ``default_backend`` names a backend that does not exist in
                ``backends``.
        """
        if not backends:
            raise ValueError(
                "At least one LLMBackendConfig is required."
            )

        self.image_resolver: ImageResolver | None = image_resolver
        self.backends: Dict[str, LLMBackendConfig] = {}
        self.backend_order: List[str] = []
        self.handlers: Dict[str, LLMBackendHandler] = {}
        for backend in backends:
            self._register_backend(backend)

        if default_backend is not None:
            if default_backend not in self.backends:
                raise ValueError(f"Unknown default backend: {default_backend}")
            self.backend_order.remove(default_backend)
            self.backend_order.insert(0, default_backend)

        self.default_backend: str = self.backend_order[0]

    # -- read-only property accessors -------------------------------------------

    @property
    def backend_configs(self) -> Dict[str, LLMBackendConfig]:
        """Return a copy of all registered backend configurations.

        Returns:
            A mapping from backend name to its ``LLMBackendConfig``.
            Mutating the returned dict does not affect the fetcher.
        """
        return dict(self.backends)

    @property
    def fallback_order(self) -> List[str]:
        """Return the current fallback order (shallow copy).

        Returns:
            Backend names in the order they will be tried, with the
            default backend first.
        """
        return list(self.backend_order)

    @property
    def default_backend_config(self) -> LLMBackendConfig:
        """Return the configuration of the default backend.

        Returns:
            The ``LLMBackendConfig`` of the backend designated as default.
        """
        return self.backends[self.default_backend]

    # -- internal backend management --------------------------------------------

    def _register_backend(self, backend: LLMBackendConfig) -> None:
        """Register a single backend and pre-create its handler.

        Args:
            backend: The backend configuration to register.

        Raises:
            ValueError: If a backend with the same name already exists.
        """
        if backend.name in self.backends:
            raise ValueError(
                f"Duplicate backend name: {backend.name}. "
                f"Already registered: {self.backends[backend.name]}"
            )
        self.backends[backend.name] = backend
        self.backend_order.append(backend.name)
        self.handlers[backend.name] = LLMBackendHandler.create_for_backend(
            self, backend
        )

    def _resolve_backends(
        self,
        backend_name: Optional[str],
        fallback_order: Optional[Sequence[str]],
    ) -> List[LLMBackendConfig]:
        """Resolve the ordered backend list for a single request.

        The resolution logic:
        1. If ``backend_name`` is given, use only that backend.
        2. Otherwise start with the default backend.
        3. Append any names from ``fallback_order`` not yet in the list.
        4. Append remaining registered backends not yet in the list.

        Args:
            backend_name:
                Explicit backend name for this request, or ``None`` to use
                the default.
            fallback_order:
                Additional backend names to try after the primary, before
                the remaining registered backends.

        Returns:
            Backend configurations in attempt order.

        Raises:
            ValueError: If ``backend_name`` is not a registered backend.
        """
        if backend_name:
            if backend_name not in self.backends:
                raise ValueError(f"Unknown backend: {backend_name}")
            names = [backend_name]
        else:
            names = [self.default_backend]
            if fallback_order:
                # ``fallback_order`` commonly includes the default backend.
                # Keep each backend to one retry budget per request so a
                # timeout cannot silently obtain a second full retry cycle.
                names.extend(
                    name for name in fallback_order
                    if name in self.backends and name not in names
                )
            names.extend(
                name for name in self.backend_order if name not in names
            )
        return [self.backends[name] for name in names]

    def _handler_for_backend(
        self, backend: LLMBackendConfig
    ) -> LLMBackendHandler:
        """Return the handler instance for a given backend configuration.

        Args:
            backend: The backend configuration whose handler is needed.

        Returns:
            The ``LLMBackendHandler`` instance registered for *backend*.
        """
        return self.handlers[backend.name]

    # -- request execution helpers ----------------------------------------------

    @staticmethod
    def _is_timeout_exception(exc: Exception) -> bool:
        """Recognise transport/provider timeouts without importing optional SDKs.

        Typed exceptions and their causal chain are authoritative.  Class-name
        and message checks are compatibility fallbacks for SDK wrappers that
        erase the original transport exception.
        """
        current: BaseException | None = exc
        seen: set[int] = set()
        messages: list[str] = []
        timeout_type_names = {
            "Timeout", "TimeoutError", "ReadTimeout", "WriteTimeout",
            "ConnectTimeout", "PoolTimeout", "ServerTimeoutError",
            "APITimeoutError",
        }
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, (TimeoutError, asyncio.TimeoutError)):
                return True
            if any(
                cls.__name__ in timeout_type_names or cls.__name__.endswith("Timeout")
                for cls in type(current).__mro__
            ):
                return True
            messages.append(str(current).casefold())
            current = current.__cause__ or current.__context__
        return any(
            marker in message
            for message in messages
            for marker in ("timeout", "timed out", "deadline exceeded")
        )

    @staticmethod
    def _normalize_exception(
        backend: LLMBackendConfig, exc: Exception
    ) -> LLMError:
        """Normalise any exception into an ``LLMError`` subclass.

        Typed timeout exceptions, provider/transport timeout classes in the
        causal chain, and known compatibility wording become
        ``LLMTimeoutError``. All other exceptions become a plain ``LLMError``.

        Args:
            backend: The backend that raised the exception (used for the
                     error message).
            exc: The original exception.

        Returns:
            An ``LLMError`` (or subclass) instance with a descriptive
            message.
        """
        message = (
            f"Backend '{backend.name}' ({backend.provider}) failed: {exc}"
        )
        if LLMFetcher._is_timeout_exception(exc):
            return LLMTimeoutError(message)
        return LLMError(message)

    def _sleep_before_retry(
        self,
        retry_index: int,
        controller: ExecutionController | None,
    ) -> None:
        """Wait with cancellation-aware exponential backoff before retrying.

        Args:
            retry_index: Zero-based index of the retry about to occur.  It
                selects delays of 1, 2, 4, then at most 8 seconds.

        Side Effects:
            Blocks the current request worker until the delay elapses or a
            terminal force-stop wakes it. The next loop check raises
            ``LLMRequestCancelled`` rather than issuing another call.
        """
        delay_seconds = min(8.0, float(2 ** max(0, retry_index)))
        if controller is None:
            time.sleep(delay_seconds)
            return
        controller.force_stopped.wait(timeout=delay_seconds)

    # -- public API -------------------------------------------------------------

    @staticmethod
    def _raise_if_force_stopped(controller: ExecutionController | None) -> None:
        """Raise the terminal cancellation error without retrying providers.

        Raises:
            LLMRequestCancelled: When the execution controller has received
            a force-stop request.
        """
        if (
            controller is not None
            and controller.stop_request is not None
            and controller.stop_request.mode is StopMode.FORCE
        ):
            raise LLMRequestCancelled("LLM request cancelled by force-stop")

    def abort_active_requests(self) -> int:
        """Close provider transports for this terminal force-stop.

        Returns:
            Number of registered backend handlers whose client transport was
            asked to close.

        Side Effects:
            Calls :meth:`LLMBackendHandler.abort_active_request` for every
            registered handler.  A closed handler is intentionally not reused:
            the owning Agent is ending after a force-stop.  Individual
            handler-close failures are ignored so one provider cannot prevent
            cancellation attempts against another.
        """
        aborted = 0
        for handler in self.handlers.values():
            try:
                aborted += int(handler.abort_active_request())
            except Exception:
                # Force-stop is best effort across provider SDKs.  The Agent
                # still exits even if a provider refuses to close its client.
                continue
        return aborted

    def prepare_request(
        self,
        msg: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.4,
        max_tokens: int = 4096,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
        context_handler: Optional[ContextHandler] = None,
        context_composer: Optional[ContextComposer] = None,
        backend_name: Optional[str] = None,
        tools: Optional[Sequence[ToolDefinition]] = None,
        stream: bool = False,
    ) -> RemoteRequestSnapshot:
        """Build the first dispatch-ready request without provider I/O.

        Args:
            msg: Current user message appended after durable context entries.
            system_prompt: Optional system instruction prepended to messages.
            temperature: Sampling temperature for the future provider request.
            max_tokens: Maximum completion tokens for the future request.
            context_handler: Optional context source used to assemble history.
            backend_name: Optional explicit backend; defaults to the normal
                first backend in fallback order.
            tools: Optional model-visible tool definitions to prepare.
            stream: Whether the eventual provider call would be streamed.

        Returns:
            Credential-free provider-neutral request snapshot for the first
            eligible backend. This method never opens a provider transport.

        Raises:
            LLMBackendError: If no backend can be resolved for the request.
        """
        messages = self._build_messages(msg, system_prompt, context_handler, context_composer)
        backends = self._resolve_backends(backend_name, self.fallback_order)
        if not backends:
            raise LLMBackendError("No backend is configured")
        _, snapshot = self._prepare_backend_request(
            backends[0], messages, temperature, max_tokens, tools, stream,
            thinking_mode=thinking_mode, reasoning_effort=reasoning_effort,
        )
        return snapshot

    def fetch(
        self,
        msg: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.4,
        max_tokens: int = 4096,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
        context_handler: Optional[ContextHandler] = None,
        context_composer: Optional[ContextComposer] = None,
        backend_name: Optional[str] = None,
        tools: Optional[Sequence[ToolDefinition]] = None,
        on_request: Optional[Callable[[RemoteRequestSnapshot], None]] = None,
        on_retry: Optional[Callable[[int], None]] = None,
        controller: ExecutionController | None = None,
    ) -> LLMOutput:
        """Execute a non-streaming completion with backend fallback and retry.

        Backends are tried in fallback order.  On timeout, the same
        backend is retried up to ``max_retries + 1`` times.  Non-timeout
        errors skip to the next backend immediately.

        When a *context* handler is provided, the message list is built
        by ``context.build_messages(system_prompt=system_prompt)``. The
        current Agent lifecycle commits the user turn through the context
        handler before dispatch. Otherwise a minimal one-shot message list
        is constructed from *msg* and *system_prompt* alone.

        Args:
            msg:
                The current user message text.
            system_prompt:
                Optional system-level instruction.
            temperature:
                Sampling temperature, passed to the backend handler.
                Defaults to 0.4.
            max_tokens:
                Maximum number of tokens in the generated response.
                Defaults to 4096.
            context_handler:
                A ``ContextHandler`` instance holding conversation history. 
                When provided, its ``build_messages`` method is used to
                construct the full message list including history.  Pass
                ``None`` for stateless single-turn calls.
            backend_name:
                Explicit backend to use for this request.  When ``None``,
                the default backend is used (with the registered fallback
                order).
            tools:
                Optional tool definitions to make available to the model.
                Accepts ``Tool`` instances or raw provider-specific schema
                dicts.  Conversion to provider format is handled by the
                backend handler.
            on_request:
                Optional observer called immediately before each provider
                attempt with a credential-free request snapshot containing
                model settings, assembled messages, and prepared tools.
            on_retry:
                Optional observer invoked with the zero-based ``attempt_index``
                of the retry about to occur, immediately before the backoff
                sleep.  It is only called when a timeout will actually be
                retried on the same backend.

        Returns:
            A normalised ``LLMOutput`` with content, reasoning, tool calls,
            and usage information.

        Raises:
            LLMBackendError:
                All candidate backends have been exhausted without
                producing a successful response.
        """
        active_handler: LLMBackendHandler | None = None

        def abort_active_handler(_request: object) -> None:
            if active_handler is not None:
                active_handler.abort_active_request()

        unregister = (
            controller.register_force_canceller(abort_active_handler)
            if controller is not None
            else None
        )
        try:
            messages = self._build_messages(msg, system_prompt, context_handler, context_composer)
            backend_errors: List[str] = []

            for backend in self._resolve_backends(backend_name, self.fallback_order):
                self._raise_if_force_stopped(controller)
                handler = self._handler_for_backend(backend)
                active_handler = handler

                attempts = self._max_attempts(backend)
                for attempt_index in range(attempts):
                    try:
                        self._raise_if_force_stopped(controller)
                        handler, snapshot, tool_name_map = self._prepare_backend_request(
                            backend, messages, temperature, max_tokens, tools, False,
                            thinking_mode=thinking_mode, reasoning_effort=reasoning_effort,
                            include_tool_name_map=True,
                        )
                        active_handler = handler
                        if on_request is not None:
                            # Emit one typed, credential-free snapshot at the
                            # application boundary before provider I/O begins.
                            on_request(snapshot)
                        raw = handler.create_completion(
                            messages=messages,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            stream=False,
                            tools=snapshot.tools,
                            thinking_mode=thinking_mode,
                            reasoning_effort=reasoning_effort,
                        )
                        self._raise_if_force_stopped(controller)
                        result = handler.normalize_completion_response(raw)
                        for call in result.tool_calls:
                            call.name = tool_name_map[1].get(call.name, call.name)
                        return result
                    except Exception as exc:
                        from .events import TracePersistenceError
                        if isinstance(exc, TracePersistenceError): raise
                        self._raise_if_force_stopped(controller)
                        error = self._normalize_exception(backend, exc)
                        if isinstance(error, LLMTimeoutError):
                            if attempt_index + 1 < attempts:
                                if on_retry is not None:
                                    on_retry(attempt_index)
                                self._sleep_before_retry(attempt_index, controller)
                                continue
                        backend_errors.append(str(error))
                        break

            raise LLMBackendError("; ".join(backend_errors))
        finally:
            active_handler = None
            if unregister is not None:
                unregister()

    def fetch_stream(
        self,
        msg: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.4,
        max_tokens: int = 4096,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
        output_reasoning: bool = False,
        context_handler: Optional[ContextHandler] = None,
        context_composer: Optional[ContextComposer] = None,
        backend_name: Optional[str] = None,
        tools: Optional[Sequence[ToolDefinition]] = None,
        on_request: Optional[Callable[[RemoteRequestSnapshot], None]] = None,
        on_retry: Optional[Callable[[int], None]] = None,
        usage_sink: Optional[TokenUsage] = None,
        attempt_observer: Any = None,
        controller: ExecutionController | None = None,
    ) -> Generator[str, None]:
        """Execute a streaming completion with backend fallback and retry.

        Behaviour is identical to ``fetch`` except that response text is
        yielded incrementally as an async generator.  If a timeout occurs
        before any text has been yielded, the backend is retried.  Once
        text has been yielded, an error on the same backend is propagated
        immediately.

        Args:
            msg:
                The current user message text.
            system_prompt:
                Optional system-level instruction.
            temperature:
                Sampling temperature.  Defaults to 0.4.
            max_tokens:
                Maximum tokens in the generated response.  Defaults to 4096.
            output_reasoning:
                When ``True``, include the model's reasoning content in the
                yielded text stream.  The exact format depends on the
                backend handler.
            context_handler:
                A ``ContextHandler`` instance holding conversation history. 
                When provided, its ``build_messages`` method is used to
                construct the full message list including history.  Pass
                ``None`` for stateless single-turn calls.
            backend_name:
                Explicit backend to use.  ``None`` means the default.
            tools:
                Optional tool definitions.  See ``fetch`` for details.
            on_request:
                Optional observer invoked immediately before provider I/O with
                the credential-free, provider-prepared streaming request.
            on_retry:
                Optional observer invoked with the zero-based ``attempt_index``
                of the retry about to occur, immediately before the backoff
                sleep.  It is only called when a timeout will actually be
                retried on the same backend before any text was yielded.
            usage_sink:
                Optional mutable ``TokenUsage`` accumulator.  When provided,
                the normalized provider usage for the completed stream is
                added to it (input/output/total/cached/reasoning tokens).
                Providers that do not report streaming usage leave it
                unchanged.

        Yields:
            Normalised text chunks from the LLM response.  Chunks are
            strings that should be concatenated to form the full response.

        Raises:
            LLMBackendError:
                All candidate backends have been exhausted without yielding
                any output.
            LLMError:
                A backend fails after partial output has already been
                yielded.  The stream cannot continue.
        """
        active_handler: LLMBackendHandler | None = None

        def abort_active_handler(_request: object) -> None:
            if active_handler is not None:
                active_handler.abort_active_request()

        unregister = (
            controller.register_force_canceller(abort_active_handler)
            if controller is not None
            else None
        )
        try:
            messages = self._build_messages(msg, system_prompt, context_handler, context_composer)
            backend_errors: List[str] = []

            for backend in self._resolve_backends(backend_name, self.fallback_order):
                self._raise_if_force_stopped(controller)
                handler = self._handler_for_backend(backend)
                active_handler = handler
                yielded_any = False

                attempts = self._max_attempts(backend)
                for attempt_index in range(attempts):
                    observed=False
                    attempt_chunks=[]
                    try:
                        self._raise_if_force_stopped(controller)
                        handler, snapshot, tool_name_map = self._prepare_backend_request(
                            backend, messages, temperature, max_tokens, tools, True,
                            thinking_mode=thinking_mode, reasoning_effort=reasoning_effort,
                            include_tool_name_map=True,
                        )
                        active_handler = handler
                        if on_request is not None:
                            on_request(snapshot)
                        if attempt_observer is not None:
                            try:attempt_observer.started(backend,snapshot)
                            except Exception as error:raise RequestObservationError('cannot persist request start') from error
                            observed=True
                        raw = handler.create_completion(
                            messages=messages,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            stream=True,
                            tools=snapshot.tools,
                            thinking_mode=thinking_mode,
                            reasoning_effort=reasoning_effort,
                        )
                        capture = StreamUsageCapture()
                        for text in handler.iter_stream_text(
                            raw, output_reasoning=output_reasoning,
                            usage_capture=capture,
                            **({"wire_name_to_internal_name": tool_name_map[1]} if tool_name_map[1] else {}),
                        ):
                            self._raise_if_force_stopped(controller)
                            yielded_any = True
                            if attempt_observer is not None:attempt_chunks.append(text)
                            yield text
                        raw_usage=capture.raw
                        normalized=handler.normalize_usage(raw_usage) if raw_usage else None
                        if usage_sink is not None and normalized is not None:add_usage(usage_sink,normalized)
                        if attempt_observer is not None:
                            try:attempt_observer.completed("".join(attempt_chunks),normalized)
                            except Exception as error:raise RequestObservationError('cannot persist request result') from error
                        return
                    except BaseException as exc:
                        from .events import TracePersistenceError
                        if isinstance(exc,(RequestObservationError,TracePersistenceError)):raise
                        if attempt_observer is not None and observed:
                            try:attempt_observer.failed(exc,"".join(attempt_chunks))
                            except Exception as error:raise RequestObservationError('cannot persist request failure') from error
                        if not isinstance(exc,Exception):raise
                        self._raise_if_force_stopped(controller)
                        error = self._normalize_exception(backend, exc)
                        if (
                            isinstance(error, LLMTimeoutError)
                            and not yielded_any
                        ):
                            if attempt_index + 1 < attempts:
                                if on_retry is not None:
                                    on_retry(attempt_index)
                                self._sleep_before_retry(attempt_index, controller)
                                continue
                        if yielded_any:
                            raise error
                        backend_errors.append(str(error))
                        break

            raise LLMBackendError("; ".join(backend_errors))
        finally:
            active_handler = None
            if unregister is not None:
                unregister()

    # -- helpers ----------------------------------------------------------------

    def _prepare_backend_request(
        self,
        backend: LLMBackendConfig,
        messages: List[JsonObject],
        temperature: float,
        max_tokens: int,
        tools: Optional[Sequence[ToolDefinition]],
        stream: bool,
        *,
        thinking_mode: str = "auto",
        reasoning_effort: str = "auto",
        include_tool_name_map: bool = False,
    ) -> tuple[LLMBackendHandler, RemoteRequestSnapshot] | tuple[LLMBackendHandler, RemoteRequestSnapshot, tuple[dict[str, str], dict[str, str]]]:
        """Prepare one backend's tool schemas and safe request snapshot.

        Args:
            backend: Resolved provider configuration for this attempt.
            messages: Fully assembled provider-neutral message sequence.
            temperature: Sampling temperature selected for the request.
            max_tokens: Completion-token cap selected for the request.
            tools: Optional model-visible tools requiring provider preparation.
            stream: Whether this request would use provider streaming.
            include_tool_name_map: When true, also return the request-local
                internal-to-wire and wire-to-internal Tool-name maps.

        Returns:
            Prepared backend handler and its credential-free request snapshot,
            plus the Tool-name maps when ``include_tool_name_map`` is set.
        """
        handler = self._handler_for_backend(backend)
        prepare_with_mapping = getattr(handler, "prepare_tools_with_mapping", None)
        if callable(prepare_with_mapping):
            provider_tools, internal_to_wire, wire_name_to_internal_name = prepare_with_mapping(tools)
        else:
            provider_tools = handler.prepare_tools(tools)
            internal_to_wire, wire_name_to_internal_name = {}, {}
        images = [ref for message in messages for ref in message.get('images', [])]
        # Provider support is an explicit allow-list, never a capability
        # guess: unsupported backends must reject image input rather than
        # silently flattening it to text (design: "Unsupported providers
        # reject image input"). Extend this set only with a handler that
        # owns native wire conversion.
        if images and backend.provider not in {'openai', 'anthropic'}:
            raise ValueError(f'Provider {backend.provider} does not support native image inputs')
        from .multimodal import MAX_REQUEST_IMAGES
        if len(images) > MAX_REQUEST_IMAGES:
            raise ValueError('Image request exceeds 20 images; compact or start a new conversation')
        snapshot = RemoteRequestSnapshot(
            provider=backend.provider, backend_name=backend.name,
            model=backend.model,
            messages=list(messages),
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
            tools=list(provider_tools or []),
            thinking_mode=thinking_mode,
            reasoning_effort=reasoning_effort,
        )
        if include_tool_name_map:
            return handler, snapshot, (internal_to_wire, wire_name_to_internal_name)
        return handler, snapshot

    @staticmethod
    def _max_attempts(backend: LLMBackendConfig) -> int:
        """Return the number of times to attempt a request for a backend.

        At least one attempt is always made, even when ``max_retries``
        is set to 0.

        Args:
            backend: The backend configuration to read ``max_retries`` from.

        Returns:
            The total number of attempts (1 + retries).
        """
        return 1 + max(0, int(backend.max_retries))

    @staticmethod
    def _build_messages(
        msg: str,
        system_prompt: Optional[str],
        context: Optional[ContextHandler],
        composer: Optional[ContextComposer] = None,
    ) -> List[JsonObject]:
        """Build the request messages, delegating history to a context handler.

        When *context* is provided, its ``build_messages()`` supplies the
        complete semantic request context, including the system prompt when
        one is provided. Without a context handler this method builds a
        stateless system-plus-user request. Messages travel as
        :class:`~llmfetcher.llm_types.RequestMessage` until the final line
        converts them to the provider-neutral mapping that the dispatch layer,
        its snapshot and the provider adapters already consume.

        Args:
            msg: The current user message text.
            system_prompt: Optional system-level instruction.
            context: An optional ``ContextHandler`` with conversation history.

        Returns:
            A list of wire-ready message mappings for the backend handler.
        """
        if context is not None:
            # Agent.run commits the user turn through add_user_message before
            # dispatch. The context handler owns the complete semantic
            # sequence, so msg is intentionally not appended a second time.
            if composer is not None:
                messages = composer.compose(
                    snapshot=ContextSnapshot(
                        handler=context,
                        system_prompt=system_prompt,
                        current_message=str(msg),
                    ),
                    system_prompt=system_prompt,
                )
            else:
                messages = context.build_messages(system_prompt=system_prompt)
            return [message.to_dict() for message in messages]

        messages: List[RequestMessage] = []
        if system_prompt:
            messages.append(RequestMessage(role="system", content=system_prompt))
        if msg:
            from .multimodal import UserMessage, validate_images
            images = validate_images(msg.images) if isinstance(msg, UserMessage) else []
            messages.append(RequestMessage(role="user", content=str(msg), images=images))

        return [message.to_dict() for message in messages]
