"""Dependency-driven execution graph for coordinating multiple agents.

The graph models each :class:`Agent` instance as a vertex and each directed
connection as a dependency edge. An agent becomes runnable as soon as all of
its direct predecessors have completed.

The execution model supports the following common topologies:

- Pass-through: one agent forwards its output to one successor.
- Fan-out: one agent broadcasts its output to multiple successors.
- Fan-in: one agent waits for multiple predecessors and aggregates their
  outputs before execution.

Additional features:

- **Mapper** (node-level): a single callable on any agent that transforms all
  predecessor outputs into the agent's input message (``set_mapper``).
  Without a mapper, a single predecessor's output is passed through directly,
  and multiple predecessors' outputs are joined with source labels.
- **Router**: dynamic successor selection — after an agent completes, a
  router function decides which downstream agents to activate.  Non-LLM
  routing nodes (``add_routing_node``) can be used as lightweight decision
  points without an Agent instance.

Dynamic mutation at runtime
---------------------------
The graph supports **runtime mutation** during :meth:`ExecutionGraph.run`:

- :meth:`dynamic_add_agent` / :meth:`dynamic_remove_agent`
- :meth:`dynamic_add_connection`

These are thread-safe and designed to be called from within an agent's tool
handlers (e.g. a coordinator LLM dynamically spawning workers).

A coordinator agent can build a sub-graph on the fly::

    # Inside a coordinator's tool handler:
    graph.dynamic_add_agent("worker_1", worker_agent)
    graph.dynamic_add_connection("coordinator", "worker_1")

When the coordinator finishes, the scheduler automatically activates its
successors — including agents added dynamically during its execution.

.. important::

   Connections must be added **before** the source agent completes.
   Adding a connection *from an already-finished agent* has no effect
   because the source's successors have already been activated.

Agents whose dependencies are satisfied are scheduled concurrently through a
thread pool. Thread-based execution is appropriate for agents whose primary
work consists of network or other I/O-bound operations.

The graph must be acyclic.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import threading
import time
from queue import Empty, SimpleQueue
from typing import Any, Callable, Iterable, Mapping, cast
from uuid import uuid4

from dataclasses import asdict
from ..identity import AgentIdentity
from ...agent import Agent, AgentRunControl, AgentRunStopped
from ...context_handlers import ContextHandlerLinear
from ...events import ExecutionEvent, ExecutionHook
from ...llm_fetcher import LLMFetcher
from ...lock_pool import LockPool, PooledLock
from ...llm_types import JsonObject, LLMBackendConfig, LLMOutput
from ..snapshots import (
    ExecutionGraphSnapshot,
    GraphCallbackIds,
    GraphDeclarativeCallbacks,
    GraphEdgeView,
    GraphNodeState,
    GraphNodeView,
    GraphSpecEdge,
    GraphSpecNode,
    SwarmViewSnapshot,
)
from ..task_bus import (
    TaskAssignment,
    TaskBus,
    TaskReport,
    append_subagent_report_instruction,
)
from .errors import AgentFailure, GraphPersistenceError
from .serialization import (
    SNAPSHOT_VERSION as _SNAPSHOT_VERSION,
    default_agent_resolver,
    default_agent_serializer,
)
from .types import (
    AgentResolver,
    AgentSerializer,
    CallbackResolver,
    CallbackSerializer,
    MapperFn,
    RouterFn,
)


# Bounded pool of per-destination save locks.  An idle destination is evicted
# once the pool exceeds its limit; a destination whose lock is held or awaited
# never is, so one snapshot file is never replaced under two different locks.
_SAVE_LOCKS = LockPool("execution_graph.save_locks")


def _save_lock(destination: Path) -> PooledLock:
    """Return the handle for the per-destination snapshot replacement lock.

    ``os.replace`` is atomic but contended on Windows: two threads replacing
    the same destination can make one fail with access denied. One lock per
    destination keeps last-writer-wins while letting independent graph files
    proceed in parallel.

    Args:
        destination: Graph snapshot file about to be replaced.

    Returns:
        A handle that resolves the destination's shared reentrant lock on every
        ``with`` and pins its pool entry only while a thread holds or awaits
        it.
    """
    return _SAVE_LOCKS.borrow(destination.resolve())


class ExecutionGraph:
    """Directed acyclic graph that schedules dependent agents concurrently.

    Each registered agent is identified by a unique string name. Directed
    connections express execution dependencies: a target agent cannot run
    until every source agent connected to it has completed.

    Root agents receive the initial message passed to :meth:`run`. Non-root
    agents receive input built from their direct predecessor outputs. For a
    single predecessor, the predecessor output is forwarded directly as text.
    For multiple predecessors, outputs are combined with source labels unless
    a custom :class:`MapperFn` has been registered via :meth:`set_mapper`.

    Args:
        max_concurrency_agents:
            Maximum number of agents that may execute concurrently.

    Raises:
        ValueError:
            If ``max_concurrency_agents`` is not greater than zero.

    Note:
        A registered :class:`Agent` instance is expected to participate in at
        most one active execution of this graph at a time unless the agent
        implementation is explicitly thread-safe.
    """

    def __init__(
        self,
        max_concurrency_agents: int = 8,
    ) -> None:
        """Initialize an empty dependency graph.

        Args:
            max_concurrency_agents: Maximum number of concurrently running
                Agent nodes.

        Raises:
            ValueError: If the concurrency limit is not positive.
        """
        if max_concurrency_agents <= 0:
            raise ValueError("max_concurrency_agents must be greater than zero")

        self.max_concurrency_agents = max_concurrency_agents

        self.agent_dict: dict[str, Agent | None] = {}

        # source -> direct successors
        self._successors: dict[str, set[str]] = {}

        # target -> direct predecessors
        self._predecessors: dict[str, set[str]] = {}

        # agent_name -> node-level mapper (predecessor outputs → input string)
        self._mappers: dict[str, MapperFn] = {}

        # Declarative callbacks created through the dynamic API have a stable
        # data representation. Keep it beside the executable closures so a
        # quiescent graph can be restored without serializing Python code.
        self._declarative_mappers: dict[str, str] = {}

        # agent_name -> post-completion router
        self._routers: dict[str, RouterFn] = {}
        self._declarative_routers: dict[str, list[str]] = {}

        # Router selection applies to successors present when the router was
        # configured; later dynamic children remain eligible by default.
        self._router_scopes: dict[str, set[str]] = {}

        # names of non-LLM routing-only nodes (no Agent instance)
        self._routing_nodes: set[str] = set()

        # Explicit assignments replace implicit predecessor-output delivery
        # for dynamically dispatched subagents.
        self.task_bus = TaskBus()
        self._task_by_agent: dict[str, str] = {}
        self._task_by_id: dict[str, str] = {}
        self._node_states: dict[str, GraphNodeState] = {}
        self._identities: dict[str, AgentIdentity] = {}
        self.execution_id: str | None = None
        self._dynamic_ready: SimpleQueue[str] = SimpleQueue()
        # Fresh user turns injected into a live scheduler, keyed by Agent.
        # Entries stay here until the scheduler submits that Agent again.
        self._user_turns: dict[str, deque[Any]] = {}
        # True only while a scheduler loop can consume injected user turns.
        self._scheduler_active = False
        # Control registry of the live scheduler loop, used to coordinate
        # per-invocation local state with queue admission.
        self._active_control: AgentRunControl | None = None

        # Topology mutations are short and independent from Agent execution.
        self._topology_lock = threading.RLock()

        # Hooks are snapshotted before invocation so user callbacks never hold
        # graph topology or hook-registration locks.
        self._hooks_lock = threading.Lock()
        self.hooks: list[ExecutionHook] = []

        # Shutdown is observed by the scheduler without sharing topology state.
        self._shutdown_requested = threading.Event()

    def __str__(self) -> str:
        """Render a thread-safe human-readable snapshot of graph topology.

        The output includes registered nodes, directed connections, and the
        concurrency limit. It deliberately delegates to
        :meth:`dynamic_get_info` so diagnostic printing and the graph-inspect
        tool always expose the same current state during dynamic mutation.

        Returns:
            Multi-line summary suitable for ``print(graph)``.
        """
        return self.dynamic_get_info()

    @staticmethod
    def _default_agent_serializer(agent_name: str, agent: Agent) -> JsonObject:
        """Serialize a standard tool-free Agent into JSON-compatible config.

        Returns:
            Versioned Agent specification that :meth:`_default_agent_resolver` restores.
        """
        return default_agent_serializer(agent_name, agent)

    @staticmethod
    def _default_agent_resolver(agent_name: str, spec: JsonObject) -> Agent:
        """Recreate a standard tool-free Agent from a persisted specification.

        Returns:
            Reconstructed Agent without application tools.
        """
        return default_agent_resolver(agent_name, spec)

    def to_snapshot(self, *, agent_serializer: AgentSerializer | None = None,
                    callback_serializer: CallbackSerializer | None = None) -> ExecutionGraphSnapshot:
        """Create a JSON-compatible snapshot of a quiescent graph.

        Args:
            agent_serializer: Optional safe Agent-to-spec adapter. Required for tools/custom contexts.
            callback_serializer: Required callback-to-stable-ID adapter when mappers or routers exist.

        Returns:
            Versioned topology, Agent specs, callback IDs, and TaskBus state.

        Raises:
            GraphPersistenceError: If executable application objects lack adapters.
        """
        serializer = agent_serializer or self._default_agent_serializer
        with self._topology_lock:
            nodes: list[GraphSpecNode] = []
            for name in sorted(self.agent_dict):
                if name in self._routing_nodes:
                    nodes.append(GraphSpecNode(name=name, kind="routing"))
                else:
                    agent = self.agent_dict[name]
                    if agent is None:
                        raise GraphPersistenceError(f"Missing Agent instance for {name!r}")
                    nodes.append(
                        GraphSpecNode(
                            name=name, kind="agent", spec=serializer(name, agent),
                            identity=self._identities.get(name, AgentIdentity()).to_json()
                        )
                    )
            custom_mappers = set(self._mappers) - set(self._declarative_mappers)
            custom_routers = set(self._routers) - set(self._declarative_routers)
            if (custom_mappers or custom_routers) and callback_serializer is None:
                raise GraphPersistenceError("Graph callbacks require callback_serializer")
            snapshot = ExecutionGraphSnapshot(
                version=_SNAPSHOT_VERSION,
                max_concurrency_agents=self.max_concurrency_agents,
                nodes=tuple(nodes),
                edges=tuple(
                    GraphSpecEdge(source=source, target=target)
                    for source in sorted(self._successors)
                    for target in sorted(self._successors[source])
                ),
                callbacks=GraphCallbackIds(
                    mappers={
                        name: callback_serializer(name, "mapper", self._mappers[name])
                        for name in custom_mappers
                    } if callback_serializer else {},
                    routers={
                        name: callback_serializer(name, "router", self._routers[name])
                        for name in custom_routers
                    } if callback_serializer else {},
                ),
                declarative_callbacks=GraphDeclarativeCallbacks(
                    mappers=dict(self._declarative_mappers),
                    routers={
                        name: tuple(targets)
                        for name, targets in self._declarative_routers.items()
                    },
                ),
                router_scopes={
                    name: tuple(sorted(scope))
                    for name, scope in self._router_scopes.items()
                },
                task_bus=self.task_bus.to_snapshot(),
                task_by_agent=dict(self._task_by_agent),
                task_by_id=dict(self._task_by_id),
            )
        try:
            json.dumps(snapshot.to_json())
        except (TypeError, ValueError) as exc:
            raise GraphPersistenceError(f"Snapshot is not JSON-compatible: {exc}") from exc
        return snapshot

    def save(self, path: str | Path, *, agent_serializer: AgentSerializer | None = None,
             callback_serializer: CallbackSerializer | None = None) -> Path:
        """Atomically save a quiescent graph snapshot to ``path``.

        Args:
            path: Destination JSON file; parent directories are created.
            agent_serializer: Optional Agent-to-spec adapter.
            callback_serializer: Optional callback-to-ID adapter.

        Returns:
            Destination path after replacement.
        """
        destination = Path(path)
        snapshot = self.to_snapshot(agent_serializer=agent_serializer, callback_serializer=callback_serializer)
        with _save_lock(destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
            temporary.write_text(json.dumps(snapshot.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(destination)
        return destination

    @classmethod
    def load(cls, path: str | Path, *, agent_resolver: AgentResolver | None = None,
             callback_resolver: CallbackResolver | None = None) -> "ExecutionGraph":
        """Load a graph snapshot into a new quiescent ExecutionGraph.

        Args:
            path: JSON file previously created by :meth:`save`.
            agent_resolver: Optional Agent spec resolver.
            callback_resolver: Required to resolve every saved mapper/router ID.

        Returns:
            New graph ready to execute.

        Raises:
            GraphPersistenceError: If snapshot structure or required resolvers are invalid.
        """
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise GraphPersistenceError(f"Invalid graph snapshot JSON: {exc}") from exc
        try:
            snapshot = ExecutionGraphSnapshot.from_json(raw)
        except ValueError as exc:
            raise GraphPersistenceError(f"Invalid graph snapshot: {exc}") from exc
        if snapshot.version != _SNAPSHOT_VERSION:
            raise GraphPersistenceError("Unsupported graph snapshot version")
        try:
            graph = cls(snapshot.max_concurrency_agents)
            resolver = agent_resolver or cls._default_agent_resolver

            def resolve_callback(
                name: str, kind: str, callback_id: str
            ) -> Callable[..., Any]:
                """Resolve one saved mapper or router identifier."""
                if callback_resolver is None:
                    raise GraphPersistenceError(
                        "Graph callbacks require callback_resolver"
                    )
                return callback_resolver(name, kind, callback_id)

            if (
                snapshot.callbacks.mappers or snapshot.callbacks.routers
            ) and callback_resolver is None:
                raise GraphPersistenceError("Graph callbacks require callback_resolver")
            for node in snapshot.nodes:
                if node.kind == "agent":
                    if node.spec is None:
                        raise ValueError(f"Agent node {node.name!r} has no spec")
                    if not graph.add_agent(node.name, resolver(node.name, node.spec)):
                        raise ValueError(f"Duplicate node {node.name}")
                    graph.set_agent_identity(node.name, **(node.identity or {}))
                else:
                    callback_id = snapshot.callbacks.routers.get(node.name)
                    if callback_id is None:
                        raise GraphPersistenceError(
                            f"Routing node {node.name!r} needs a saved router"
                        )
                    if not graph.add_routing_node(
                        node.name,
                        resolve_callback(node.name, "router", callback_id),
                    ):
                        raise ValueError(f"Duplicate node {node.name}")
            for edge in snapshot.edges:
                graph.add_connection(edge.source, edge.target)
            for name, mode in snapshot.declarative_callbacks.mappers.items():
                graph._restore_declarative_mapper(name, mode)
            for name, targets in snapshot.declarative_callbacks.routers.items():
                graph._restore_declarative_router(name, list(targets))
            for name, callback_id in snapshot.callbacks.mappers.items():
                graph.set_mapper(
                    name, resolve_callback(name, "mapper", callback_id)
                )
            for name, callback_id in snapshot.callbacks.routers.items():
                if name not in graph._routing_nodes:
                    graph.set_router(
                        name, resolve_callback(name, "router", callback_id)
                    )
            graph._router_scopes = {
                name: set(targets)
                for name, targets in snapshot.router_scopes.items()
            }
            graph.task_bus = TaskBus.from_snapshot(snapshot.task_bus)
            graph._task_by_agent = dict(snapshot.task_by_agent)
            graph._task_by_id = dict(snapshot.task_by_id)
            return graph
        except GraphPersistenceError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise GraphPersistenceError(f"Invalid graph snapshot: {exc}") from exc

    # -- hook registration -------------------------------------------------

    def add_hook(self, hook: ExecutionHook) -> None:
        """Register a hook that receives every :class:`ExecutionEvent`.

        Args:
            hook: Callback invoked for future graph and Agent events.

        Returns:
            None.
        """
        with self._hooks_lock:
            self.hooks.append(hook)

    def remove_hook(self, hook: ExecutionHook) -> bool:
        """Remove one previously registered execution hook.

        Args:
            hook: Exact callback object previously passed to :meth:`add_hook`.

        Returns:
            ``True`` when the hook was registered and removed; otherwise
            ``False``.
        """
        with self._hooks_lock:
            try:
                self.hooks.remove(hook)
            except ValueError:
                return False
            return True

    def set_agent_identity(self, agent_name: str, *, origin="unknown", created_by=None, participation="workflow") -> None:
        """Restore explicit facts without changing scheduling or task state."""
        identity = AgentIdentity(origin, created_by, participation)
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                raise KeyError(agent_name)
            self._identities[agent_name] = identity

    def task_history_snapshot(self):
        """Copy immutable task history for the host's atomic durable mirror."""
        return self.task_bus.to_snapshot()

    def restore_task_history(self, snapshot):
        """Restore audit/mailboxes; interrupted work is never rescheduled."""
        import copy
        snapshot = copy.deepcopy(snapshot)
        snapshot["task_states"] = {
            key: "interrupted" if state == "running" else "cancelled" if state == "queued" else state
            for key, state in snapshot.get("task_states", {}).items()
        }
        bus = TaskBus.from_snapshot(snapshot)
        with self._topology_lock:
            self.task_bus = bus
            self._task_by_id = {row["id"]: row["recipient"] for row in snapshot.get("assignments", [])}
            self._task_by_agent = {}
            for row in snapshot.get("assignments", []):
                name = row["recipient"]
                identity = self._identities.get(name)
                if name in self.agent_dict and identity and identity.participation == "task":
                    self._task_by_agent[name] = row["id"]

    def _validate_report_target(self, agent_name, reply_to):
        if reply_to == agent_name or reply_to not in self.agent_dict or reply_to in self._routing_nodes:
            raise ValueError("reply_to must identify another existing Agent")
        cursor = reply_to
        seen = {agent_name}
        states = self.task_bus.task_states()
        while cursor:
            if cursor in seen:
                raise ValueError("active report relation would form a cycle")
            seen.add(cursor)
            task_id = self._task_by_agent.get(cursor)
            if not task_id or states.get(task_id) not in {"queued", "running"}:
                break
            cursor = self.task_bus.get_assignment(task_id).reply_to

    def view_snapshot(self) -> SwarmViewSnapshot:
        """Expose explicit current topology and separate immutable task audit."""
        with self._topology_lock:
            history = self.task_bus.to_snapshot()
            reports = {row["task_id"]: row for row in history["reports"]}
            tasks = tuple({**row, "state": history["task_states"].get(row["id"]),
                           "report": reports.get(row["id"])} for row in history["assignments"])
            nodes = []
            for name in sorted(self.agent_dict):
                task_id = self._task_by_agent.get(name)
                task = self.task_bus.get_assignment(task_id) if task_id else None
                identity = self._identities.get(name, AgentIdentity())
                nodes.append(GraphNodeView(
                    id=name, kind="routing" if name in self._routing_nodes else "agent",
                    dynamic=identity.origin == "runtime", parent=task.reply_to if task else None,
                    origin=identity.origin, created_by=identity.created_by, participation=identity.participation,
                    dispatched_by=task.dispatched_by if task else None, task_id=task_id))
            edges = tuple(GraphEdgeView(source=source, target=target, kind="dependency")
                          for source in sorted(self._successors) for target in sorted(self._successors[source]))
            return SwarmViewSnapshot(nodes=tuple(nodes), edges=edges,
                max_concurrency_agents=self.max_concurrency_agents, assignments=dict(self._task_by_id),
                task_states=dict(history["task_states"]), node_states=dict(self._node_states), tasks=tasks)

    def finalize_tasks(self) -> dict[str, str]:
        """Close every unfinished dynamic task after the scheduler stops.

        Running tasks become ``interrupted`` and never-started tasks become
        ``cancelled``. Existing completed or failed task outcomes are
        preserved.

        Returns:
            Mapping of task identifiers changed during finalization.

        Side Effects:
            Emits one ``task:finalized`` lifecycle event for every changed
            task so observers persist the same terminal view.
        """
        changed = self.task_bus.finalize_unfinished()
        with self._topology_lock:
            agents = dict(self._task_by_id)
        for task_id, state in changed.items():
            agent_name = agents.get(task_id, "")
            assignment = self.task_bus.get_assignment(task_id)
            self._emit(
                "graph",
                agent_name,
                "task:finalized",
                f"Task {task_id} finalized as {state}",
                data={
                    "task_id": task_id,
                    "state": state,
                    "plan_task_id": assignment.plan_task_id,
                },
            )
        return changed

    def request_shutdown(self) -> None:
        """Ask the scheduler to stop submitting further runnable Agents.

        Already-running Agents are not interrupted by this method because the
        graph deliberately does not hold locks across model or tool calls.

        Returns:
            None.
        """
        self._shutdown_requested.set()
        with self._topology_lock:
            self._scheduler_active = False
            self._user_turns.clear()

    def _emit(
        self,
        source: str,
        agent_name: str,
        event_type: str,
        message: str = "",
        data: Any = None,
    ) -> None:
        """Fire an event to all registered hooks.

        A single failed hook does not crash the execution.
        """
        message = "" if message is None else str(message)
        self._record_node_state(agent_name, event_type, message, data)
        event = ExecutionEvent(
            source=source,
            agent_name=agent_name,
            event_type=event_type,
            message=message,
            data=data,
        )
        with self._hooks_lock:
            hooks = tuple(self.hooks)
        for hook in hooks:
            try:
                hook(event)
            except Exception as error:
                from ...events import TracePersistenceError
                if isinstance(error, TracePersistenceError): raise
                pass  # optional hooks remain isolated

    def _record_node_state(
        self,
        agent_name: str,
        event_type: str,
        message: str,
        data: Any,
    ) -> None:
        """Project one lifecycle event into the UI-facing node state cache.

        Args:
            agent_name: Graph node named by the event; blank graph-wide events
                are ignored.
            event_type: Lifecycle type emitted by an Agent or scheduler.
            message: Human-readable latest activity.
            data: Optional event payload used for task terminal outcomes.

        Returns:
            None.

        Side Effects:
            Replaces the named entry in ``_node_states`` under the topology
            lock.
        """
        if not agent_name:
            return
        state = ""
        if event_type in {"task:dispatched", "agent:queued"}:
            state = "queued"
        elif event_type in {"agent:completed", "agent:complete"}:
            state = "completed"
        elif event_type in {"agent:failed", "agent:error"}:
            state = "failed"
        elif event_type == "agent:stopped":
            state = "interrupted"
        elif event_type == "task:report_missing":
            state = "failed"
        elif event_type == "task:reported":
            report_status = str(data.get("status", "")) if isinstance(data, Mapping) else ""
            state = TaskBus._state_for_report_status(report_status)
        elif event_type == "task:finalized":
            state = str(data.get("state", "")) if isinstance(data, Mapping) else ""
        elif event_type.startswith("agent:"):
            state = "running"
        if not state:
            return
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                # A dynamically removed node must not resurrect orphan UI
                # state through late lifecycle events. Task audit records
                # remain in the TaskBus and _task_by_id.
                return
            task_id = self._task_by_agent.get(agent_name, "")
            self._node_states[agent_name] = GraphNodeState(
                state=state,
                message=message,
                updated_at=time.time(),
                task_id=task_id or None,
            )

    def _attach_agent_events(self, agent: Agent) -> None:
        """Forward one graph member's lifecycle events to graph hooks.

        Args:
            agent: Newly registered Agent whose model and tool events should
                be visible to graph observers.

        Side Effects:
            Registers a lightweight forwarding hook when ``agent`` implements
            ``add_hook``. Lightweight test or application runners that expose
            only ``run`` remain valid graph nodes. The graph never mutates a
            forwarded event and preserves its agent name, type and tool data.
        """
        def forward(event: ExecutionEvent) -> None:
            """Relay one Agent event through the graph's hook collection."""
            # Preserve Agent payloads, while correlating every worker lifecycle
            # record with its TaskBus assignment and optional browser plan leaf.
            # This makes plan supervision an observer of real execution rather
            # than a second scheduler.
            data = dict(event.data) if isinstance(event.data, Mapping) else event.data
            with self._topology_lock:
                task_id = self._task_by_agent.get(event.agent_name, "")
            if task_id:
                assignment = self.task_bus.get_assignment(task_id)
                if not isinstance(data, dict):
                    data = {"agent_data": data}
                data.setdefault("task_id", task_id)
                data.setdefault("plan_task_id", assignment.plan_task_id)
            self._emit(event.source, event.agent_name, event.event_type, event.message, data)

        agent.add_hook(forward)

    # ------------------------------------------------------------------
    # Graph construction  —  agents
    # ------------------------------------------------------------------

    def add_agent(
        self,
        agent_name: str,
        agent_instance: Agent,
    ) -> bool:
        """Register an agent as a graph vertex.

        Args:
            agent_name:
                Unique name used to reference the agent in graph operations.
            agent_instance:
                Agent instance executed when this vertex becomes ready.

        Returns:
            ``True`` if the agent was registered. ``False`` if another agent
            already uses ``agent_name``.
        """
        with self._topology_lock:
            if agent_name in self.agent_dict:
                return False
            self._identities[agent_name] = AgentIdentity("blueprint")
            self.agent_dict[agent_name] = agent_instance
            self._successors[agent_name] = set()
            self._predecessors[agent_name] = set()
            self._node_states[agent_name] = GraphNodeState(
                state="idle",
                message="尚未开始",
                updated_at=0.0,
            )
            # Tag the agent so its own hook events carry its graph name.
            agent_instance._agent_name_in_graph = agent_name
            self._attach_agent_events(agent_instance)
            return True

    def add_routing_node(
        self,
        name: str,
        router: RouterFn,
    ) -> bool:
        """Register a lightweight non-LLM routing node.

        A routing node has no ``Agent`` instance — it simply evaluates
        *router* on its input and activates the successors it returns.
        This is useful for conditional branching without an LLM round-trip.

        Args:
            name:
                Unique node name.
            router:
                Function that receives the input text and returns the
                list of successor names to activate.

        Returns:
            ``True`` if the node was registered. ``False`` if *name* is
            already taken by an agent or another routing node.
        """
        with self._topology_lock:
            if name in self.agent_dict:
                return False
            self.agent_dict[name] = None  # sentinel — no Agent
            self._successors[name] = set()
            self._predecessors[name] = set()
            self._routing_nodes.add(name)
            self._routers[name] = router
            self._node_states[name] = GraphNodeState(
                state="idle",
                message="尚未开始",
                updated_at=0.0,
            )
            return True

    def remove_agent(self, agent_name: str) -> bool:
        """Remove an agent and every edge connected to it.

        Any mapper or router registered for the agent is also removed.

        Args:
            agent_name:
                Name of the registered agent to remove.

        Returns:
            ``True`` if the agent existed and was removed. ``False`` if no
            registered agent uses ``agent_name``.
        """
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                return False
            for predecessor in self._predecessors[agent_name]:
                self._successors[predecessor].discard(agent_name)
            for successor in self._successors[agent_name]:
                self._predecessors[successor].discard(agent_name)
            del self.agent_dict[agent_name]
            del self._successors[agent_name]
            del self._predecessors[agent_name]
            self._mappers.pop(agent_name, None)
            self._routers.pop(agent_name, None)
            self._router_scopes.pop(agent_name, None)
            self._routing_nodes.discard(agent_name)
            self._node_states.pop(agent_name, None)
            self._identities.pop(agent_name, None)
            return True

    # ------------------------------------------------------------------
    # Graph construction  —  edges
    # ------------------------------------------------------------------

    def add_connection(
        self,
        source: str,
        target: str,
    ) -> bool:
        """Add a directed dependency edge from one agent to another.

        After the edge is added, ``target`` waits for ``source`` to complete
        before it may execute.

        Args:
            source:
                Name of the predecessor agent.
            target:
                Name of the successor agent.

        Returns:
            ``True`` if the edge was added. ``False`` if the same edge already
            exists.

        Raises:
            KeyError:
                If either agent name is not registered.
            ValueError:
                If ``source`` and ``target`` refer to the same agent.

        Note:
            This method does not immediately detect longer cycles. Cycles are
            detected when :meth:`run` is called.
        """
        with self._topology_lock:
            self._require_agent(source)
            self._require_agent(target)
            if source == target:
                raise ValueError("An agent cannot connect to itself.")
            if target in self._successors[source]:
                return False
            self._successors[source].add(target)
            self._predecessors[target].add(source)
            return True

    def add_split(
        self,
        source: str,
        targets: list[str],
    ) -> None:
        """Broadcast one agent's output to multiple successor agents.

        This operation adds one ordinary dependency edge from ``source`` to
        each target. Every target receives the same source output unless a
        custom mapper on the target changes the aggregation.

        Args:
            source:
                Name of the agent whose output is broadcast.
            targets:
                Names of agents that depend on ``source``.

        Raises:
            KeyError:
                If ``source`` or any target name is not registered.
            ValueError:
                If a target is identical to ``source``.
        """
        for target in targets:
            self.add_connection(source, target)

    def add_gather(
        self,
        sources: list[str],
        target: str,
        mapper: MapperFn | None = None,
    ) -> None:
        """Make one agent depend on and aggregate multiple source agents.

        The target becomes runnable only after every source has completed.
        If *mapper* is provided, it is registered on the target — it
        receives a ``{source_name: raw_output}`` mapping and must return
        the input string for the target agent.

        This is sugar for ``add_connection`` calls followed by
        ``set_mapper(target, mapper)``.

        Args:
            sources:
                Names of predecessor agents whose outputs are gathered.
            target:
                Name of the agent that consumes the gathered outputs.
            mapper:
                Optional node-level mapper for the target agent.

        Raises:
            KeyError:
                If any source or the target is not registered.
            ValueError:
                If a source is identical to ``target``.
        """
        for source in sources:
            self.add_connection(source, target)

        if mapper is not None:
            self.set_mapper(target, mapper)

    # ------------------------------------------------------------------
    # Graph construction  —  mappers (node-level)
    # ------------------------------------------------------------------

    def set_mapper(
        self,
        agent_name: str,
        mapper: MapperFn,
    ) -> None:
        """Set a node-level mapper on *agent_name*.

        The mapper receives a ``{predecessor_name: raw_output}`` mapping
        and must return the string that the agent receives as input.

        This replaces the default aggregation behaviour (single-predecessor
        passthrough, multi-predecessor label-join).

        Args:
            agent_name:
                Name of a registered agent.
            mapper:
                Callable that converts predecessor outputs into a string.

        Raises:
            KeyError:
                If *agent_name* is not registered.
        """
        with self._topology_lock:
            self._require_agent(agent_name)
            self._mappers[agent_name] = mapper

    # ------------------------------------------------------------------
    # Graph construction  —  routers (dynamic successor selection)
    # ------------------------------------------------------------------

    def set_router(
        self,
        agent_name: str,
        router: RouterFn,
    ) -> None:
        """Attach a post-completion router to an existing agent.

        After the agent finishes, *router* is called with its output text
        and must return the list of successor names to activate.  Any
        successor *not* in the returned list is skipped — its dependency
        count is never decremented and it will never run (unless another
        path satisfies its dependencies).

        Args:
            agent_name:
                Name of a registered agent (not a routing node).
            router:
                Function that receives the agent's output text and
                returns successor names to activate.

        Raises:
            KeyError:
                If *agent_name* is not registered or is a routing node.
        """
        with self._topology_lock:
            self._require_agent(agent_name)
            if agent_name in self._routing_nodes:
                raise KeyError(
                    f"{agent_name!r} is a routing-only node — use "
                    "``add_routing_node`` to set the router at creation time"
                )
            self._routers[agent_name] = router
            self._router_scopes[agent_name] = set(self._successors[agent_name])

    def remove_router(self, agent_name: str) -> bool:
        """Remove a post-completion router from an agent.

        After removal, all registered successors are activated normally.

        Returns:
            ``True`` if a router existed and was removed.
        """
        with self._topology_lock:
            if agent_name not in self._routers:
                return False
            del self._routers[agent_name]
            self._router_scopes.pop(agent_name, None)
            return True

    # ------------------------------------------------------------------
    # Dynamic mutation  —  thread-safe, usable during run()
    # ------------------------------------------------------------------

    def dispatch_task(
        self,
        *,
        agent_name: str,
        agent_instance: Agent,
        objective: str,
        handoff: str,
        reply_to: str,
        expected_artifacts: Iterable[str] = (),
        task_id: str = "",
        plan_task_id: str = "",
        dispatched_by: str | None = None,
        created_by: str | None = None,
    ) -> TaskAssignment:
        """Create a worker, deliver an explicit task, and queue it to run.

        Dependency edges are not required for this operation. The worker is
        scheduled independently so its coordinator can wait for reports while
        still running. The assignment, not a predecessor's raw output, is the
        only initial input delivered to the worker.

        Args:
            agent_name: Unique graph name for the new worker.
            agent_instance: Worker Agent configured with task-report tools.
            objective: Concrete worker objective.
            handoff: Bounded coordinator state relevant to the objective.
            reply_to: Coordinator Agent that receives the structured report.
            expected_artifacts: Optional paths or names expected at close.
            task_id: Optional caller-provided durable task identifier.
            plan_task_id: Optional external leaf-plan identifier kept only for
                lifecycle correlation and browser supervision.

        Returns:
            Immutable task assignment accepted by the task bus.

        Raises:
            ValueError: If the Agent name already exists or task fields are invalid.
        """
        with self._topology_lock:
            self._validate_report_target(agent_name, reply_to)
            if agent_name in self.agent_dict:
                raise ValueError(f"Agent {agent_name!r} 已存在")
            assignment = self.task_bus.create_assignment(
                recipient=agent_name,
                reply_to=reply_to,
                objective=objective,
                handoff=handoff,
                expected_artifacts=expected_artifacts,
                task_id=task_id,
                plan_task_id=plan_task_id,
                dispatched_by=dispatched_by, execution_id=self.execution_id,
            )
            self._identities[agent_name] = AgentIdentity("runtime", created_by if created_by is not None else dispatched_by, "task")
            self.agent_dict[agent_name] = agent_instance
            self._successors[agent_name] = set()
            self._predecessors[agent_name] = set()
            self._task_by_agent[agent_name] = assignment.id
            self._task_by_id[assignment.id] = agent_name
            self._node_states[agent_name] = GraphNodeState(
                state="queued",
                message="等待调度",
                task_id=assignment.id,
                updated_at=time.time(),
            )
            agent_instance.system_prompt = append_subagent_report_instruction(
                agent_instance.system_prompt
            )
            agent_instance._agent_name_in_graph = agent_name
            self._attach_agent_events(agent_instance)
        self._dynamic_ready.put(agent_name)
        self._emit(
            "graph",
            agent_name,
            "task:dispatched",
            f"Task {assignment.id} dispatched to {agent_name}",
            data={
                "task_id": assignment.id,
                "identity": self._identities.get(agent_name, AgentIdentity()).to_json(),
                "task": {**asdict(assignment), "state": "queued", "report": None},
                "reply_to": assignment.reply_to,
                "objective": assignment.objective,
                "plan_task_id": assignment.plan_task_id,
            },
        )
        return assignment

    def task_id_for_agent(self, agent_name: str) -> str:
        """Return the latest TaskBus assignment owned by one worker.

        Args:
            agent_name: Existing dispatched worker identity.

        Returns:
            Current task identifier used by its report handler.

        Raises:
            KeyError: If the Agent is not a dispatched worker.
        """
        with self._topology_lock:
            task_id = self._task_by_agent.get(agent_name)
            if not task_id:
                raise KeyError(f"Agent {agent_name!r} has no task assignment")
            return task_id

    def rollback_task(self, agent_name: str) -> dict[str, str]:
        """Close one unpublished task without manufacturing a report.

        Used when host-side dispatch rollback removes a freshly created worker.
        Existing terminal tasks are left unchanged.
        """
        with self._topology_lock:
            task_id = self._task_by_agent.get(agent_name)
            if not task_id:
                return {}
            try:
                assignment = self.task_bus.get_assignment(task_id)
            except KeyError:
                return {}
            current = self.task_bus.task_states().get(task_id)
            terminal = "interrupted" if current == "running" else "cancelled"
            changed = self.task_bus.set_terminal_state(task_id, terminal)
            plan_task_id = assignment.plan_task_id
        if changed:
            self._emit(
                "graph", agent_name, "task:finalized",
                f"Task {task_id} rolled back as {terminal}",
                data={"task_id": task_id, "state": terminal, "plan_task_id": plan_task_id},
            )
            return {task_id: terminal}
        return {}

    def redispatch_task(
        self,
        *,
        agent_name: str,
        objective: str,
        handoff: str,
        reply_to: str,
        expected_artifacts: Iterable[str] = (),
        task_id: str = "",
        plan_task_id: str = "",
        dispatched_by: str | None = None,
        created_by: str | None = None,
        requested_by: str | None = None,
    ) -> TaskAssignment:
        """Assign a fresh task to an existing terminal dispatched worker.

        Args:
            agent_name: Existing worker to reactivate without recreating it.
            objective: New concrete objective delivered in its task package.
            handoff: Bounded coordinator state relevant to the new objective.
            reply_to: Coordinator receiving the new structured report.
            expected_artifacts: Optional output references expected for this run.
            task_id: Optional new task identity; generated when empty.
            plan_task_id: Optional external leaf-plan identifier for the new
                assignment. Earlier assignment bindings remain immutable.
            requested_by: Optional caller identity. When supplied, only the
                dispatcher of the worker's current task may revive it.

        Returns:
            Newly queued assignment. Earlier task records remain immutable.

        Raises:
            ValueError: If the worker is unknown, was not dispatched through
                TaskBus, its current assignment is not terminal, or the caller
                does not own that assignment.

        Side Effects:
            Retains the Agent instance and topology, advances only its current
            TaskBus pointer, queues it for the active scheduler, and emits a
            ``task:redispatched`` lifecycle event.
        """
        terminal_states = {"completed", "failed", "interrupted", "cancelled"}
        with self._topology_lock:
            self._validate_report_target(agent_name, reply_to)
            agent = self.agent_dict.get(agent_name)
            previous_task_id = self._task_by_agent.get(agent_name)
            if agent is None or not previous_task_id:
                raise ValueError(f"Agent {agent_name!r} is not a dispatched worker")
            if requested_by is not None:
                previous_assignment = self.task_bus.get_assignment(previous_task_id)
                if previous_assignment.dispatched_by != requested_by:
                    raise ValueError(
                        f"Agent {agent_name!r} is not owned by {requested_by!r}"
                    )
            previous_state = self.task_bus.task_states().get(previous_task_id)
            if previous_state not in terminal_states:
                raise ValueError(
                    f"Agent {agent_name!r} cannot be revived while task "
                    f"{previous_task_id!r} is {previous_state or 'unknown'}"
                )
            agent.system_prompt = append_subagent_report_instruction(
                agent.system_prompt
            )
            assignment = self.task_bus.create_assignment(
                recipient=agent_name,
                reply_to=reply_to,
                objective=objective,
                handoff=handoff,
                expected_artifacts=expected_artifacts,
                task_id=task_id,
                plan_task_id=plan_task_id,
                dispatched_by=dispatched_by, execution_id=self.execution_id,
            )
            # Keep the old task-id mapping for audit/history while making
            # report_task and the scheduler resolve this new assignment.
            self._task_by_agent[agent_name] = assignment.id
            self._task_by_id[assignment.id] = agent_name
            self._node_states[agent_name] = GraphNodeState(
                state="queued",
                message="已复活，等待新任务调度",
                task_id=assignment.id,
                updated_at=time.time(),
            )
            # Reset while still holding the topology lock so a stop received
            # after queue publication applies to the revived invocation.
            self._reset_control_for_invocation(agent_name)
        self._dynamic_ready.put(agent_name)
        self._emit(
            "graph",
            agent_name,
            "task:redispatched",
            f"Task {assignment.id} redispatched to {agent_name}",
            data={
                "task_id": assignment.id,
                "identity": self._identities.get(agent_name, AgentIdentity()).to_json(),
                "task": {**asdict(assignment), "state": "queued", "report": None},
                "previous_task_id": previous_task_id,
                "reply_to": assignment.reply_to,
                "objective": assignment.objective,
                "plan_task_id": assignment.plan_task_id,
            },
        )
        return assignment

    def report_task(
        self,
        *,
        task_id: str,
        reporter: str,
        status: str,
        summary: str,
        findings: Iterable[str] = (),
        evidence: Iterable[str] = (),
        artifacts: Iterable[str] = (),
        open_questions: Iterable[str] = (),
        recommended_next_action: str = "",
    ) -> TaskReport:
        """Accept a structured worker report without forwarding raw output.

        Args:
            task_id: Task identifier supplied in the worker assignment.
            reporter: Logical name of the reporting worker.
            status: Terminal report status.
            summary: Bounded worker conclusion.
            findings: Key claims or observations.
            evidence: URLs or concise evidence descriptions.
            artifacts: References to persisted detailed output.
            open_questions: Unresolved follow-up questions.
            recommended_next_action: Suggested coordinator action.

        Returns:
            Accepted immutable report.
        """
        report = self.task_bus.submit_report(
            task_id=task_id,
            reporter=reporter,
            status=status,
            summary=summary,
            findings=findings,
            evidence=evidence,
            artifacts=artifacts,
            open_questions=open_questions,
            recommended_next_action=recommended_next_action,
        )
        self._emit(
            "graph",
            reporter,
            "task:reported",
            f"Task {task_id} reported to {report.recipient}",
            data={
                **report.as_dict(),
                "plan_task_id": self.task_bus.get_assignment(task_id).plan_task_id,
            },
        )
        return report

    def wait_for_reports(
        self,
        task_ids: Iterable[str],
        timeout_seconds: float,
        *,
        requested_by: str | None = None,
    ) -> list[TaskReport]:
        """Block until requested structured reports arrive or time expires.

        Args:
            task_ids: Task identifiers expected by the coordinator.
            timeout_seconds: Maximum wait duration in seconds.

        Returns:
            Available reports in requested task order.

        Raises:
            ValueError: If a requested task is unknown or outside the caller's
                task scope.
        """
        ids = tuple(dict.fromkeys(str(task_id) for task_id in task_ids if str(task_id)))
        if requested_by is not None:
            for task_id in ids:
                try:
                    assignment = self.task_bus.get_assignment(task_id)
                except KeyError as exc:
                    raise ValueError(f"Unknown task {task_id!r}") from exc
                if requested_by not in {assignment.dispatched_by, assignment.reply_to}:
                    raise ValueError(
                        f"Task {task_id!r} is not accessible to {requested_by!r}"
                    )
        return self.task_bus.wait_for_reports(ids, timeout_seconds)

    def dynamic_add_agent(
        self,
        agent_name: str,
        agent_instance: Agent,
        *, created_by: str | None = None,
    ) -> str:
        """Register an Agent node while a graph run is active.

        Args:
            agent_name: Unique logical name for the new node.
            agent_instance: Agent instance that executes when ready.

        Returns:
            Status text describing registration or a duplicate-name error.
        """
        with self._topology_lock:
            if agent_name in self.agent_dict:
                return f"Error: agent '{agent_name}' already exists"

            self._identities[agent_name] = AgentIdentity("runtime", created_by)
            self.agent_dict[agent_name] = agent_instance
            self._successors[agent_name] = set()
            self._predecessors[agent_name] = set()
            agent_instance._agent_name_in_graph = agent_name
            self._attach_agent_events(agent_instance)

        self._emit("graph", agent_name, "dynamic:add_agent",
                    f"Agent '{agent_name}' created", data={"identity": self._identities[agent_name].to_json()})
        return f"Agent '{agent_name}' created"

    def dynamic_remove_agent(self, agent_name: str) -> str:
        """Dynamically remove an agent and its edges during execution.

        Returns a status message for the calling LLM.
        """
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                return f"Error: agent '{agent_name}' does not exist"

            for predecessor in self._predecessors[agent_name]:
                self._successors[predecessor].discard(agent_name)
            for successor in self._successors[agent_name]:
                self._predecessors[successor].discard(agent_name)

            del self.agent_dict[agent_name]
            del self._successors[agent_name]
            del self._predecessors[agent_name]
            self._mappers.pop(agent_name, None)
            self._routers.pop(agent_name, None)
            self._router_scopes.pop(agent_name, None)
            self._routing_nodes.discard(agent_name)
            self._node_states.pop(agent_name, None)
            self._identities.pop(agent_name, None)

            self._emit("graph", agent_name, "dynamic:remove_agent", f"Agent '{agent_name}' removed")
            return f"Agent '{agent_name}' removed"

    def dynamic_add_connection(self, source: str, target: str) -> str:
        """Dynamically add a dependency edge during execution.

        The edge is only effective if *source* has not yet completed
        (i.e. the source agent is still running when this method is called).
        After the source finishes, the scheduler automatically activates all
        successors — including those added dynamically.

        Returns a status message for the calling LLM.
        """
        with self._topology_lock:
            if source not in self.agent_dict:
                return f"Error: source agent '{source}' does not exist"
            if target not in self.agent_dict:
                return f"Error: target agent '{target}' does not exist"
            if source == target:
                return "Error: an agent cannot connect to itself"
            if target in self._successors[source]:
                return f"Connection already exists: {source} -> {target}"

            self._successors[source].add(target)
            self._predecessors[target].add(source)

        self._emit(
            "graph", source, "dynamic:connect",
            f"{source} -> {target}",
            data={"source": source, "target": target},
        )
        return f"Connected: {source} -> {target}"

    def dynamic_remove_connection(self, source: str, target: str) -> str:
        """Remove one dependency edge while the graph is editable.

        Args:
            source: Existing predecessor agent name.
            target: Existing successor agent name.

        Returns:
            Status text for the coordinator Agent.
        """
        with self._topology_lock:
            if source not in self.agent_dict or target not in self.agent_dict:
                return f"Error: unknown agent in connection {source} -> {target}"
            if target not in self._successors[source]:
                return f"Connection does not exist: {source} -> {target}"
            self._successors[source].remove(target)
            self._predecessors[target].remove(source)
        self._emit("graph", source, "dynamic:disconnect", f"{source} -/-> {target}", data={"source": source, "target": target})
        return f"Disconnected: {source} -/-> {target}"

    def dynamic_set_mapper(self, agent_name: str, mode: str) -> str:
        """Set a safe declarative input aggregator on an Agent node.

        Args:
            agent_name: Target Agent receiving predecessor outputs.
            mode: ``labelled``, ``concat``, or ``json``.

        Returns:
            Status text for the coordinator Agent.
        """
        if mode not in {"labelled", "concat", "json"}:
            return "Error: mapper mode must be one of concat, json, labelled"
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                return f"Error: agent '{agent_name}' does not exist"
            self._restore_declarative_mapper(agent_name, mode)
        self._emit("graph", agent_name, "dynamic:set_mapper", f"Mapper '{mode}' set on {agent_name}", data={"agent": agent_name, "mode": mode})
        return f"Mapper '{mode}' set on {agent_name}"

    def dynamic_set_router(self, agent_name: str, targets: list[str]) -> str:
        """Set a declarative router selecting a fixed successor subset.

        Args:
            agent_name: Source Agent whose completion will route execution.
            targets: Successor names to activate after source completion.

        Returns:
            Status text for the coordinator Agent.
        """
        with self._topology_lock:
            if agent_name not in self.agent_dict:
                return f"Error: agent '{agent_name}' does not exist"
            unknown = [target for target in targets if target not in self.agent_dict]
            if unknown:
                return f"Error: unknown router targets: {', '.join(unknown)}"
            self._routers[agent_name] = lambda _output: list(targets)
            self._declarative_routers[agent_name] = list(targets)
            self._router_scopes[agent_name] = set(self._successors[agent_name])
        self._emit("graph", agent_name, "dynamic:set_router", f"Router set on {agent_name}", data={"agent": agent_name, "targets": targets})
        return f"Router set on {agent_name}: {', '.join(targets) or '(none)'}"

    @staticmethod
    def _mapper_for_mode(mode: str) -> MapperFn:
        """Return the built-in mapper function for one persisted mode.

        Args:
            mode: Declarative mapper identity: ``labelled``, ``concat``, or
                ``json``.

        Returns:
            Pure mapper callable corresponding to ``mode``.

        Raises:
            ValueError: If the persisted mode is unsupported.
        """
        modes = {
            "labelled": lambda outputs: "\n\n".join(f"[{name}]\n{value}" for name, value in sorted(outputs.items())),
            "concat": lambda outputs: "\n\n".join(str(value) for _, value in sorted(outputs.items())),
            "json": lambda outputs: json.dumps(outputs, ensure_ascii=False, indent=2, default=str),
        }
        try:
            return modes[mode]
        except KeyError as exc:
            raise ValueError(f"Unsupported declarative mapper mode {mode!r}") from exc

    def _restore_declarative_mapper(self, agent_name: str, mode: str) -> None:
        """Install one persisted declarative mapper without emitting an event.

        Args:
            agent_name: Existing target Agent identity.
            mode: Built-in mapper mode serialized in a graph snapshot.

        Raises:
            ValueError: If the target or mode is invalid.
        """
        if agent_name not in self.agent_dict:
            raise ValueError(f"Unknown mapper agent {agent_name!r}")
        self._mappers[agent_name] = self._mapper_for_mode(mode)
        self._declarative_mappers[agent_name] = mode

    def _restore_declarative_router(self, agent_name: str, targets: list[str]) -> None:
        """Install one persisted fixed router without emitting an event.

        Args:
            agent_name: Existing source Agent identity.
            targets: Existing Agent identities selected after completion.

        Raises:
            ValueError: If the source or any target is unknown.
        """
        if agent_name not in self.agent_dict:
            raise ValueError(f"Unknown router agent {agent_name!r}")
        unknown = [target for target in targets if target not in self.agent_dict]
        if unknown:
            raise ValueError(f"Unknown router targets: {', '.join(unknown)}")
        self._routers[agent_name] = lambda _output: list(targets)
        self._declarative_routers[agent_name] = list(targets)
        self._router_scopes[agent_name] = set(self._successors[agent_name])

    def dynamic_get_info(self) -> str:
        """Return the current graph state as a structured string.

        Useful for LLM agents that need to inspect the graph topology
        before deciding which agents to create or connect.
        """
        with self._topology_lock:
            lines = ["Current agents:"]
            for name in sorted(self.agent_dict):
                agent = self.agent_dict[name]
                if agent is None:
                    lines.append(f"  {name} (routing node)")
                else:
                    lines.append(f"  {name} (Agent)")
            lines.append("")
            lines.append("Current connections:")
            for source in sorted(self._successors):
                targets = sorted(self._successors[source])
                if not targets:
                    lines.append(f"  {source} -> (none)")
                else:
                    for target in targets:
                        lines.append(f"  {source} -> {target}")
            lines.append("")
            lines.append(f"Concurrency limit: {self.max_concurrency_agents}")
            task_agents = dict(self._task_by_id)
        task_states = self.task_bus.task_states()
        if task_states:
            lines.append("")
            lines.append("Task assignments:")
            for task_id, state in sorted(task_states.items()):
                agent_name = task_agents.get(task_id, "(removed)")
                lines.append(f"  {task_id} -> {agent_name} ({state})")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def _reset_control_for_invocation(self, agent_name: str) -> None:
        """Coordinate fresh local stop state with accepted queue admission."""
        control = self._active_control
        reset = getattr(control, "reset_for_new_invocation", None)
        if callable(reset):
            reset(agent_name)

    def invoke_agent(self, agent_name: str, message: Any) -> bool:
        """Queue one fresh user turn for a concrete Agent in the active run.

        The turn is scheduled by the same concurrency-limited scheduler as the
        current turn.  It receives only ``message`` as its input and does not
        activate graph successors, matching a browser-targeted turn.

        Args:
            agent_name: Registered Agent identity to invoke.
            message: User message (or ``UserMessage``) for the new turn.

        Returns:
            ``True`` when the turn was accepted into the live scheduler,
            ``False`` when no scheduler is accepting turns.

        Raises:
            KeyError: If the identity is unknown or is not an executable Agent.
        """
        with self._topology_lock:
            if not self._scheduler_active:
                return False
            if agent_name not in self.agent_dict or agent_name in self._routing_nodes:
                raise KeyError(agent_name)
            # Fresh local stop state belongs to the accepted invocation and
            # is installed before the turn becomes visible to the scheduler.
            self._reset_control_for_invocation(agent_name)
            self._user_turns.setdefault(agent_name, deque()).append(message)
            current = self._node_states.get(agent_name)
            queue_event = current is None or current.state not in {"queued", "running"}
        if queue_event:
            self._emit(
                "graph", agent_name, "agent:queued",
                "用户消息已排队等待调度", data={"source": "user_invoke"},
            )
        return True

    def _has_pending_user_turns(self) -> bool:
        """Return whether any injected user turn is still waiting to be run."""
        with self._topology_lock:
            return any(self._user_turns.values())

    def _enqueue_user_turns(
        self,
        ready: deque[str],
        running_names: set[str],
    ) -> None:
        """Move eligible injected user turns into the local ready queue.

        Args:
            ready: Scheduler-owned FIFO queue of ready Agent identities.
            running_names: Agents that already own a running future.
        """
        with self._topology_lock:
            queued = set(ready)
            for agent_name in list(self._user_turns):
                pending = self._user_turns.get(agent_name)
                if not pending:
                    self._user_turns.pop(agent_name, None)
                    continue
                if agent_name not in self.agent_dict or agent_name in self._routing_nodes:
                    self._user_turns.pop(agent_name, None)
                    continue
                if agent_name in running_names or agent_name in queued:
                    continue
                ready.append(agent_name)
                queued.add(agent_name)

    def _take_user_turn(self, agent_name: str) -> tuple[bool, Any]:
        """Pop the next injected user turn for one Agent, if present."""
        with self._topology_lock:
            pending = self._user_turns.get(agent_name)
            if not pending:
                self._user_turns.pop(agent_name, None)
                return False, None
            message = pending.popleft()
            if not pending:
                self._user_turns.pop(agent_name, None)
            return True, message

    def run(
        self,
        message: str,
        max_rounds: int | None = None,
        control: AgentRunControl | None = None,
        target_agent: str | None = None,
        entry_agent: str | None = None,
    ) -> dict[str, Any]:
        """Execute the graph with live user-triggered Agent invocation enabled.

        Args:
            message: Initial user input supplied to the scheduler.
            max_rounds: Maximum rounds passed to every Agent.
            control: Optional cooperative control registry.
            target_agent: Concrete Agent to run in isolation.
            entry_agent: Single initial graph root; mutually exclusive with
                ``target_agent``.

        Returns:
            Mapping of executed Agent names to raw outputs.
        """
        with self._topology_lock:
            if not self.agent_dict:
                return {}
            self._scheduler_active = True
            self._active_control = control
        try:
            return self._run_impl(
                message, max_rounds=max_rounds, control=control,
                target_agent=target_agent, entry_agent=entry_agent,
            )
        finally:
            with self._topology_lock:
                self._scheduler_active = False
                self._user_turns.clear()
                self._active_control = None

    def _run_impl(
        self,
        message: str,
        max_rounds: int | None = None,
        control: AgentRunControl | None = None,
        target_agent: str | None = None,
        entry_agent: str | None = None,
    ) -> dict[str, Any]:
        """Execute the graph using dependency-driven concurrent scheduling.

        Root agents receive ``message`` directly. Whenever an agent finishes,
        each successor's unresolved dependency count is decremented. A
        successor is submitted immediately once all of its predecessors have
        completed; execution does not wait for an entire topological level.

        If the completed agent has a post-completion :class:`RouterFn`
        attached, only the successors returned by the router are activated.
        Non-LLM routing nodes (added via :meth:`add_routing_node`) are
        evaluated synchronously — they produce no output themselves.

        Args:
            message:
                Initial input message supplied independently to every root
                agent.
            max_rounds: Maximum rounds passed to every Agent; ``0`` means
                unlimited and ``None`` uses each Agent's default.
            control:
                Optional cooperative control. A registry implementing
                ``for_agent(name)`` supplies independent Agent-scoped views;
                legacy controls are still shared unchanged.
            target_agent:
                Optional concrete Agent to execute in isolation. Its normal
                predecessors and successors are not scheduled for this turn.
            entry_agent:
                Optional Agent used as the only initial root while preserving
                normal successor activation and dynamic dispatch. Mutually
                exclusive with ``target_agent``.

        Returns:
            Mapping from every executed agent name to its raw output. A failed
            agent maps to an :class:`AgentFailure` marker instead of an output.
            Routing-only nodes are **not** included in the returned dict.

        Raises:
            ValueError:
                If the graph contains a cycle or a deadlock.
            AgentRunStopped:
                If a cooperative stop was requested while agents were running.

        Note:
            An individual Agent exception is **not** fatal: it is recorded as
            an :class:`AgentFailure` in the returned mapping, published as an
            ``agent:failed`` event, and (for dispatched tasks) delivered to
            the coordinator as a ``status="failed"`` task report. The rest of
            the graph continues executing; dependents of the failed Agent are
            skipped rather than run with fabricated input.
        """
        with self._topology_lock:
            if not self.agent_dict:
                return {}
            if target_agent is not None and target_agent not in self.agent_dict:
                raise KeyError(f"Unknown Agent: {target_agent}")
            if entry_agent is not None and entry_agent not in self.agent_dict:
                raise KeyError(f"Unknown entry Agent: {entry_agent}")
            if target_agent is not None and entry_agent is not None:
                raise ValueError("target_agent and entry_agent are mutually exclusive")
        self._shutdown_requested.clear()

        self._emit("graph", "", "graph:start", str(message))

        with self._topology_lock:
            remaining_dependencies = {
                name: len(self._predecessors[name])
                for name in self.agent_dict
            }

            task_states = self.task_bus.task_states()
            # Persisted dispatched workers remain graph vertices across
            # browser turns. Their terminal assignment must not turn them
            # into implicit roots on every later ``run`` invocation.
            if target_agent is not None:
                ready = deque((target_agent,))
            elif entry_agent is not None:
                if remaining_dependencies.get(entry_agent, 0) != 0:
                    raise ValueError(
                        f"Entry Agent {entry_agent!r} has unresolved predecessors"
                    )
                ready = deque((entry_agent,))
            else:
                ready = deque(
                    name
                    for name, dependency_count in remaining_dependencies.items()
                    if dependency_count == 0
                    and task_states.get(self._task_by_agent.get(name, ""))
                    not in {"completed", "failed", "interrupted", "cancelled"}
                )

            if not ready:
                raise ValueError("Execution graph contains a cycle")

        outputs: dict[str, Any] = {}
        running: dict[Future[Any], str] = {}
        running_agents: dict[Future[Any], Agent] = {}
        running_task_ids: dict[Future[Any], str | None] = {}
        running_user_turns: dict[Future[Any], bool] = {}
        running_controls: dict[Future[Any], AgentRunControl | None] = {}
        routed_out: set[str] = set()

        def control_for(agent_name: str) -> AgentRunControl | None:
            """Resolve an Agent-local view while retaining legacy controls."""
            resolver = getattr(control, "for_agent", None)
            return resolver(agent_name) if callable(resolver) else control

        def abandon_queued(agent_name: str) -> None:
            """Consume the local controller of a queued turn skipped by stop."""
            dropper = getattr(control, "abandon_queued_invocation", None)
            if callable(dropper):
                dropper(agent_name)

        def target_stopped(agent_name: str) -> bool:
            """Return whether this concrete Agent was stopped before submit."""
            checker = getattr(control, "should_stop", None)
            if not callable(checker):
                return False
            try:
                return bool(checker(agent_name))
            except TypeError:
                return bool(checker())

        def interrupt_assignment(agent_name: str, task_id: str | None) -> None:
            """Close a queued/running worker and wake its report recipient."""
            if task_id:
                report = self.task_bus.interrupt_task(
                    task_id, agent_name, "Worker 已按用户请求停止。"
                )
                if report is not None:
                    self._emit(
                        "graph", agent_name, "task:reported",
                        f"Task {task_id} interrupted",
                        data=report.as_dict(),
                    )
            self._emit("graph", agent_name, "agent:stopped", "Agent stopped by user")

        with ThreadPoolExecutor(
            max_workers=self.max_concurrency_agents
        ) as executor:
            while not self._shutdown_requested.is_set():
                if not (
                    ready
                    or running
                    or not self._dynamic_ready.empty()
                    or self._has_pending_user_turns()
                ):
                    # Atomically close user-turn acceptance before leaving the
                    # loop; an invocation racing with this check either appears
                    # in _user_turns and keeps the loop alive, or is rejected.
                    with self._topology_lock:
                        pending = any(self._user_turns.values())
                        if not pending:
                            self._scheduler_active = False
                    if pending:
                        continue
                    break
                # Dynamic dispatches (``dispatch_task`` / ``revive_agent``)
                # belong to the turn that created them in every mode: a
                # browser-targeted turn still owns the workers it revives.
                # Skipping this drain left them queued forever.
                self._drain_dynamic_ready(ready, remaining_dependencies)
                # User-invoked agents enter the same ready queue and therefore
                # obey the same max_concurrency_agents limit.
                self._enqueue_user_turns(ready, set(running.values()))
                # --- submit ready agents up to the concurrency limit ----
                while (
                    ready
                    and len(running) < self.max_concurrency_agents
                    and not self._shutdown_requested.is_set()
                ):
                    agent_name = ready.popleft()

                    with self._topology_lock:
                        is_routing_node = agent_name in self._routing_nodes
                        if agent_name not in self.agent_dict:
                            continue
                        # A browser-targeted turn and a live user invocation
                        # both carry a fresh user message. Workers drained from
                        # ``_dynamic_ready`` keep their task-assignment path.
                        has_user_turn, user_message = self._take_user_turn(agent_name)
                        targeted_turn = (
                            target_agent is not None
                            and agent_name == target_agent
                        )
                        browser_turn = has_user_turn or targeted_turn
                        if has_user_turn:
                            input_message = user_message
                        elif targeted_turn:
                            input_message = message
                        else:
                            input_message = self._build_input(
                                agent_name=agent_name,
                                initial_message=message,
                                outputs=outputs,
                            )
                        routing_fn = self._routers.get(agent_name)
                        agent_instance = self.agent_dict.get(agent_name)
                        task_id = self._task_by_agent.get(agent_name)
                        if browser_turn:
                            # A fresh user turn never replays an older task
                            # assignment or reports against it on completion.
                            task_id = None

                    # A targeted stop closes queued work without submitting it
                    # to the executor and immediately informs the coordinator.
                    if target_stopped(agent_name):
                        abandon_queued(agent_name)
                        interrupt_assignment(agent_name, task_id)
                        outputs[agent_name] = AgentFailure(
                            agent_name=agent_name,
                            error="Agent stopped by user",
                            exception=AgentRunStopped("Agent stopped by user"),
                        )
                        with self._topology_lock:
                            stack = list(self._successors.get(agent_name, ()))
                            while stack:
                                node = stack.pop()
                                if node in routed_out:
                                    continue
                                routed_out.add(node)
                                stack.extend(self._successors.get(node, ()))
                        continue

                    if task_id:
                        assignment = self.task_bus.claim_assignment(task_id)
                        input_message = self._render_assignment(assignment)

                    # Routing callbacks are external code and must run outside
                    # the topology lock.
                    if is_routing_node:
                        if routing_fn is None:
                            raise RuntimeError(f"Routing node {agent_name!r} has no router")
                        outputs[agent_name] = input_message
                        selected = routing_fn(input_message)
                        selected_set = set(selected)
                        with self._topology_lock:
                            successors = tuple(self._successors.get(agent_name, ()))
                            for successor in successors:
                                if successor not in selected_set:
                                    routed_out.add(successor)
                            self._activate(
                                agent_name, selected,
                                remaining_dependencies, ready,
                            )
                        continue

                    if agent_instance is None:
                        continue

                    self._emit(
                        "graph", agent_name, "agent:submitted",
                        str(message),
                    )

                    agent_control = control_for(agent_name)
                    begin = getattr(agent_control, "begin_invocation", None)
                    if callable(begin):
                        begin()
                    run_kwargs: dict[str, Any] = {"control": agent_control}
                    if max_rounds is not None:
                        run_kwargs["max_rounds"] = max_rounds
                    # Agent events reach graph hooks via the permanent
                    # ``forward`` relay installed by _attach_agent_events at
                    # registration; no per-submission hook bookkeeping here.
                    try:
                        future: Future = executor.submit(
                            agent_instance.run,
                            input_message,
                            **run_kwargs,
                        )
                    except Exception:
                        end = getattr(agent_control, "end_invocation", None)
                        if callable(end):
                            end()
                        raise
                    running[future] = agent_name
                    running_agents[future] = agent_instance
                    running_task_ids[future] = task_id
                    running_user_turns[future] = browser_turn
                    running_controls[future] = agent_control

                if not running:
                    # Nothing is running and nothing is left to submit (the
                    # loop above only leaves ``ready`` non-empty when the
                    # concurrency limit is hit). Close invocation acceptance
                    # atomically so a late wake-up is never accepted into an
                    # already-finished scheduler.
                    with self._topology_lock:
                        pending = any(self._user_turns.values())
                        if not pending:
                            self._scheduler_active = False
                    if pending:
                        continue
                    break
                if self._shutdown_requested.is_set():
                    break

                # --- poll with timeout for Ctrl+C responsiveness -------
                completed_futures, _ = wait(
                    running,
                    timeout=0.5,
                    return_when=FIRST_COMPLETED,
                )

                if not completed_futures:
                    # timeout — continue loop (allows shutdown check)
                    continue

                for future in completed_futures:
                    agent_name = running.pop(future)
                    agent_instance = running_agents.pop(future)
                    task_id = running_task_ids.pop(future, None)
                    browser_turn = running_user_turns.pop(future, False)
                    finished_control = running_controls.pop(future, None)
                    end = getattr(finished_control, "end_invocation", None)
                    if callable(end):
                        end()

                    try:
                        outputs[agent_name] = future.result()
                        self._emit(
                            "graph", agent_name, "agent:completed",
                            f"Agent completed",
                            data={"output_len": len(str(outputs[agent_name]))},
                        )
                        if task_id:
                            missing_report = self.task_bus.fail_unreported_task(
                                task_id,
                                agent_name,
                                "Worker 已完成，但没有通过 report_task 提交结构化报告。",
                            )
                            if missing_report is not None:
                                self._emit(
                                    "graph",
                                    agent_name,
                                    "task:report_missing",
                                    f"Task {task_id} finished without report_task",
                                    data={
                                        **missing_report.as_dict(),
                                        "plan_task_id": self.task_bus.get_assignment(task_id).plan_task_id,
                                    },
                                )
                    except Exception as exc:
                        if isinstance(exc, AgentRunStopped):
                            # A global stop preserves the historical abort
                            # behavior; a local stop is isolated like a failed
                            # dependency and delivers an interruption report.
                            global_stop = target_stopped("all")
                            if global_stop:
                                if task_id:
                                    self.task_bus.interrupt_task(
                                        task_id, agent_name, "Worker 随整个运行停止。"
                                    )
                                for pending_future in running:
                                    pending_future.cancel()
                                raise
                            interrupt_assignment(agent_name, task_id)
                            outputs[agent_name] = AgentFailure(
                                agent_name=agent_name,
                                error=str(exc) or "Agent stopped by user",
                                exception=exc,
                            )
                            if not browser_turn:
                                with self._topology_lock:
                                    stack = list(self._successors.get(agent_name, ()))
                                    while stack:
                                        node = stack.pop()
                                        if node in routed_out:
                                            continue
                                        routed_out.add(node)
                                        stack.extend(self._successors.get(node, ()))
                            continue
                        # --- Non-fatal agent failure ----------------------
                        # A failed Agent is a data point, not a swarm crash.
                        # The failure is delivered to the coordinator through
                        # the task bus (status="failed" report) and to
                        # observers through the agent:failed event, while the
                        # rest of the graph keeps executing.
                        if task_id:
                            self.task_bus.fail_unreported_task(
                                task_id,
                                agent_name,
                                f"Worker 运行失败：{str(exc)[:1000]}",
                            )
                        self._emit(
                            "graph", agent_name, "agent:failed",
                            str(exc),
                            data={"error": str(exc)},
                        )
                        outputs[agent_name] = AgentFailure(
                            agent_name=agent_name,
                            error=str(exc),
                            exception=exc,
                        )
                        # Dependents of a failed Agent cannot run (their input
                        # is missing); mark the whole downstream as skipped so
                        # the graph neither deadlocks nor fabricates input.
                        # A browser user turn is not a graph traversal.
                        if not browser_turn:
                            with self._topology_lock:
                                stack = list(self._successors.get(agent_name, ()))
                                while stack:
                                    node = stack.pop()
                                    if node in routed_out:
                                        continue
                                    routed_out.add(node)
                                    stack.extend(self._successors.get(node, ()))
                        continue

                    # Snapshot topology state, then invoke any user-defined
                    # router without blocking concurrent dynamic mutations.
                    with self._topology_lock:
                        routing_fn = self._routers.get(agent_name)
                        successors = tuple(self._successors.get(agent_name, ()))
                        router_scope = set(self._router_scopes.get(agent_name, successors))
                    if target_agent is not None or browser_turn:
                        # Targeted and injected user turns are deliberately
                        # not graph traversals: only that Agent runs.
                        continue
                    if routing_fn is not None:
                        output_text = self._output_to_text(outputs[agent_name])
                        selected = list(routing_fn(output_text))
                        selected.extend(
                            successor for successor in successors
                            if successor not in router_scope
                        )
                        selected_set = set(selected)
                        with self._topology_lock:
                            for successor in successors:
                                if successor not in selected_set:
                                    routed_out.add(successor)
                            self._activate(
                                agent_name, selected,
                                remaining_dependencies, ready,
                            )
                    else:
                        with self._topology_lock:
                            self._activate(
                                agent_name, successors,
                                remaining_dependencies, ready,
                            )

        # --- final validation: detect deadlocks -------------------------
        with self._topology_lock:
            if target_agent is not None:
                never_ran = []
            else:
                reachable = None
                if entry_agent is not None:
                    reachable = set()
                    stack = [entry_agent]
                    while stack:
                        name = stack.pop()
                        if name in reachable:
                            continue
                        reachable.add(name)
                        stack.extend(self._successors.get(name, ()))
                never_ran = [
                    n for n in self.agent_dict
                    if n not in outputs
                    and n not in self._routing_nodes
                    and n not in routed_out
                    and (reachable is None or n in reachable)
                ]
        if never_ran:
            unresolved = {
                n: remaining_dependencies.get(n, -1)
                for n in never_ran
                if remaining_dependencies.get(n, 0) > 0
            }
            if unresolved:
                raise ValueError(
                    "Execution graph contains a cycle or unresolved "
                    f"dependencies: {unresolved}"
                )

        self._emit(
            "graph", "", "graph:complete",
            f"Swarm finished, {len(outputs)} agent(s) executed",
            data={"agent_count": len(outputs), "agents": list(outputs.keys())},
        )

        return outputs

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _activate(
        self,
        completed_agent: str,
        successors: Iterable[str],
        remaining_dependencies: dict[str, int],
        ready: deque[str],
    ) -> None:
        """Decrement dependency counts and enqueue ready successors.

        Handles both statically-registered and dynamically-added agents.
        For dynamically-added agents (not yet in *remaining_dependencies*),
        computes the full dependency count from :attr:`_predecessors`.
        """
        for successor in successors:
            if successor in remaining_dependencies:
                remaining_dependencies[successor] -= 1
                if remaining_dependencies[successor] == 0:
                    ready.append(successor)
            elif successor in self.agent_dict:
                # Dynamically-added agent — compute full dep count from
                # current predecessors (one of which just completed).
                deps = len(self._predecessors[successor])
                remaining_dependencies[successor] = deps - 1
                if remaining_dependencies[successor] == 0:
                    ready.append(successor)

    def _drain_dynamic_ready(
        self,
        ready: deque[str],
        remaining_dependencies: dict[str, int],
    ) -> None:
        """Move explicitly dispatched workers into the local scheduler queue.

        Args:
            ready: Local FIFO queue owned by the scheduler loop.
            remaining_dependencies: Mutable dependency counters for this run.

        Returns:
            None.
        """
        while True:
            try:
                agent_name = self._dynamic_ready.get_nowait()
            except Empty:
                return
            with self._topology_lock:
                if agent_name not in self.agent_dict:
                    continue
                if agent_name in remaining_dependencies:
                    # Already a graph vertex this run. Skip it when it is
                    # already scheduled (initial ready deque or an activated
                    # successor) or when its current assignment is not queued
                    # (running or terminal). Only a mid-run revival of a
                    # previously-terminal worker needs re-scheduling here: it
                    # has no predecessors and a fresh queued assignment.
                    if agent_name in ready:
                        continue
                    task_id = self._task_by_agent.get(agent_name, "")
                    if self.task_bus.task_states().get(task_id) != "queued":
                        continue
                    if self._predecessors[agent_name]:
                        continue
                    remaining_dependencies[agent_name] = 0
                else:
                    remaining_dependencies[agent_name] = 0
            ready.append(agent_name)

    @staticmethod
    def _render_assignment(assignment: TaskAssignment) -> str:
        """Render one explicit task package without exposing raw peer output.

        Args:
            assignment: Structured task package claimed by a worker.

        Returns:
            Bounded model input containing task and coordinator handoff only.
        """
        artifact_text = ", ".join(assignment.expected_artifacts) or "None"
        handoff = assignment.handoff or "No more assignment info."
        return (
            f"Quest ID: {assignment.id}\n"
            f"Target: {assignment.objective}\n"
            f"Coordinator handoff: {handoff}\n"
            f"Expected artifact: {artifact_text}\n\n"
            "After finishing your job, a call for tool report_task for structured abstract, evidence, reference for artifact and problems needs to solve SHOULD be done."
        )

    def _build_input(
        self,
        agent_name: str,
        initial_message: str,
        outputs: Mapping[str, Any],
    ) -> str:
        """Build the input message for one ready agent.

        If the agent has a node-level mapper (set via :meth:`set_mapper`),
        it receives all predecessor outputs and returns the input string.
        Otherwise, the default strategy is:

        - Single predecessor: pass through the output directly.
        - Multiple predecessors: join with ``[Output from <name>]`` labels.
        """
        predecessors = sorted(self._predecessors[agent_name])

        if not predecessors:
            return initial_message

        # Collect predecessor outputs
        predecessor_outputs = {
            predecessor: outputs[predecessor]
            for predecessor in predecessors
        }

        # Node-level mapper replaces the default aggregation entirely
        mapper = self._mappers.get(agent_name)
        if mapper is not None:
            return mapper(predecessor_outputs)

        # Single predecessor — pass through directly
        if len(predecessor_outputs) == 1:
            output = next(iter(predecessor_outputs.values()))
            return self._output_to_text(output)

        # Multiple predecessors — join with labels
        parts = [
            f"[Output from {predecessor}]\n"
            f"{self._output_to_text(output)}"
            for predecessor, output in predecessor_outputs.items()
        ]

        return "\n\n---\n\n".join(parts)

    @staticmethod
    def _output_to_text(output: Any) -> str:
        """Convert an arbitrary agent output into message text.

        If the output exposes a non-``None`` ``content`` attribute, that value
        is preferred. Otherwise, ``str(output)`` is used.
        """
        if isinstance(output, LLMOutput) and output.content is not None:
            return str(output.content)

        return str(output)

    def _require_agent(self, agent_name: str) -> None:
        """Ensure that an agent name is registered.

        Args:
            agent_name:
                Name to validate.

        Raises:
            KeyError:
                If the name does not identify a registered agent.
        """
        if agent_name not in self.agent_dict:
            raise KeyError(f"Unknown agent: {agent_name!r}")
