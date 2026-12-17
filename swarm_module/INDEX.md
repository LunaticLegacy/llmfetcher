# llmfetcher/swarm_module/ — Multi-Agent Swarm INDEX

Dependency-driven execution graph, concurrent scheduler and inter-agent
reporting used by Angelus sessions.

| File | Responsibility |
|---|---|
| `execution_graph.py` | `ExecutionGraph` DAG, `AgentFailure`, `GraphPersistenceError`, and the `MapperFn` / `RouterFn` contracts. |
| `swarm.py` | `AgentSwarm` dependency scheduler, lifetime usage aggregation and quiescent save/load. |
| `task_bus.py` | `TaskBus` structured task/report mailbox; `TaskAssignment`, `TaskReport`. |
| `__init__.py` | Public exports. |

## Boundaries

- Graph persistence is owned here; `AgentSwarm.save` / `.load` delegate to
  quiescent `ExecutionGraph` snapshots.
- Built-in declarative mapper/router choices serialize as data; arbitrary
  callbacks require an explicit registry.
- Reports are bounded; raw worker transcripts are never forwarded as handoff.

<!-- BEGIN GENERATED SYMBOL MAP -->

## Function Map

| Source | Function / method | Input types | Output type | Semantics |
|---|---|---|---|---|
| [execution_graph/errors.py](execution_graph/errors.py#L32) | `AgentFailure.__str__` | `None` | `str` | Implement `AgentFailure.__str__`. |
| [execution_graph/graph.py](execution_graph/graph.py#L119) | `_save_lock` | `destination: Path` | `threading.RLock` | Return the per-destination lock serialising snapshot replacement. |
| [execution_graph/graph.py](execution_graph/graph.py#L229) | `ExecutionGraph.__str__` | `None` | `str` | Render a thread-safe human-readable snapshot of graph topology. |
| [execution_graph/graph.py](execution_graph/graph.py#L243) | `ExecutionGraph._default_agent_serializer` | `agent_name: str, agent: Agent` | `JsonObject` | Serialize a standard tool-free Agent into JSON-compatible config. |
| [execution_graph/graph.py](execution_graph/graph.py#L252) | `ExecutionGraph._default_agent_resolver` | `agent_name: str, spec: JsonObject` | `Agent` | Recreate a standard tool-free Agent from a persisted specification. |
| [execution_graph/graph.py](execution_graph/graph.py#L260) | `ExecutionGraph.to_snapshot` | `agent_serializer: AgentSerializer \| None, callback_serializer: CallbackSerializer \| None` | `ExecutionGraphSnapshot` | Create a JSON-compatible snapshot of a quiescent graph. |
| [execution_graph/graph.py](execution_graph/graph.py#L334) | `ExecutionGraph.save` | `path: str \| Path, agent_serializer: AgentSerializer \| None, callback_serializer: CallbackSerializer \| None` | `Path` | Atomically save a quiescent graph snapshot to ``path``. |
| [execution_graph/graph.py](execution_graph/graph.py#L356) | `ExecutionGraph.load` | `path: str \| Path, agent_resolver: AgentResolver \| None, callback_resolver: CallbackResolver \| None` | `'ExecutionGraph'` | Load a graph snapshot into a new quiescent ExecutionGraph. |
| [execution_graph/graph.py](execution_graph/graph.py#L447) | `ExecutionGraph.add_hook` | `hook: ExecutionHook` | `None` | Register a hook that receives every :class:`ExecutionEvent`. |
| [execution_graph/graph.py](execution_graph/graph.py#L459) | `ExecutionGraph.remove_hook` | `hook: ExecutionHook` | `bool` | Remove one previously registered execution hook. |
| [execution_graph/graph.py](execution_graph/graph.py#L476) | `ExecutionGraph.set_agent_identity` | `agent_name: str, origin: Any, created_by: Any, participation: Any` | `None` | Restore explicit facts without changing scheduling or task state. |
| [execution_graph/graph.py](execution_graph/graph.py#L484) | `ExecutionGraph.task_history_snapshot` | `None` | `Any` | Copy immutable task history for the host's atomic durable mirror. |
| [execution_graph/graph.py](execution_graph/graph.py#L488) | `ExecutionGraph.restore_task_history` | `snapshot: Any` | `Any` | Restore audit/mailboxes; interrupted work is never rescheduled. |
| [execution_graph/graph.py](execution_graph/graph.py#L507) | `ExecutionGraph._validate_report_target` | `agent_name: Any, reply_to: Any` | `Any` | Implement `ExecutionGraph._validate_report_target`. |
| [execution_graph/graph.py](execution_graph/graph.py#L522) | `ExecutionGraph.view_snapshot` | `None` | `SwarmViewSnapshot` | Expose explicit current topology and separate immutable task audit. |
| [execution_graph/graph.py](execution_graph/graph.py#L545) | `ExecutionGraph.finalize_tasks` | `None` | `dict[str, str]` | Close every unfinished dynamic task after the scheduler stops. |
| [execution_graph/graph.py](execution_graph/graph.py#L578) | `ExecutionGraph.request_shutdown` | `None` | `None` | Ask the scheduler to stop submitting further runnable Agents. |
| [execution_graph/graph.py](execution_graph/graph.py#L589) | `ExecutionGraph._emit` | `source: str, agent_name: str, event_type: str, message: str, data: Any` | `None` | Fire an event to all registered hooks. |
| [execution_graph/graph.py](execution_graph/graph.py#L619) | `ExecutionGraph._record_node_state` | `agent_name: str, event_type: str, message: str, data: Any` | `None` | Project one lifecycle event into the UI-facing node state cache. |
| [execution_graph/graph.py](execution_graph/graph.py#L678) | `ExecutionGraph._attach_agent_events` | `agent: Agent` | `None` | Forward one graph member's lifecycle events to graph hooks. |
| [execution_graph/graph.py](execution_graph/graph.py#L714) | `ExecutionGraph.add_agent` | `agent_name: str, agent_instance: Agent` | `bool` | Register an agent as a graph vertex. |
| [execution_graph/graph.py](execution_graph/graph.py#L748) | `ExecutionGraph.add_routing_node` | `name: str, router: RouterFn` | `bool` | Register a lightweight non-LLM routing node. |
| [execution_graph/graph.py](execution_graph/graph.py#L785) | `ExecutionGraph.remove_agent` | `agent_name: str` | `bool` | Remove an agent and every edge connected to it. |
| [execution_graph/graph.py](execution_graph/graph.py#L820) | `ExecutionGraph.add_connection` | `source: str, target: str` | `bool` | Add a directed dependency edge from one agent to another. |
| [execution_graph/graph.py](execution_graph/graph.py#L861) | `ExecutionGraph.add_split` | `source: str, targets: list[str]` | `None` | Broadcast one agent's output to multiple successor agents. |
| [execution_graph/graph.py](execution_graph/graph.py#L887) | `ExecutionGraph.add_gather` | `sources: list[str], target: str, mapper: MapperFn \| None` | `None` | Make one agent depend on and aggregate multiple source agents. |
| [execution_graph/graph.py](execution_graph/graph.py#L927) | `ExecutionGraph.set_mapper` | `agent_name: str, mapper: MapperFn` | `None` | Set a node-level mapper on *agent_name*. |
| [execution_graph/graph.py](execution_graph/graph.py#L958) | `ExecutionGraph.set_router` | `agent_name: str, router: RouterFn` | `None` | Attach a post-completion router to an existing agent. |
| [execution_graph/graph.py](execution_graph/graph.py#L992) | `ExecutionGraph.remove_router` | `agent_name: str` | `bool` | Remove a post-completion router from an agent. |
| [execution_graph/graph.py](execution_graph/graph.py#L1011) | `ExecutionGraph.dispatch_task` | `agent_name: str, agent_instance: Agent, objective: str, handoff: str, reply_to: str, expected_artifacts: Iterable[str], task_id: str, plan_task_id: str, dispatched_by: str \| None, created_by: str \| None` | `TaskAssignment` | Create a worker, deliver an explicit task, and queue it to run. |
| [execution_graph/graph.py](execution_graph/graph.py#L1097) | `ExecutionGraph.task_id_for_agent` | `agent_name: str` | `str` | Return the latest TaskBus assignment owned by one worker. |
| [execution_graph/graph.py](execution_graph/graph.py#L1115) | `ExecutionGraph.rollback_task` | `agent_name: str` | `dict[str, str]` | Close one unpublished task without manufacturing a report. |
| [execution_graph/graph.py](execution_graph/graph.py#L1142) | `ExecutionGraph.redispatch_task` | `agent_name: str, objective: str, handoff: str, reply_to: str, expected_artifacts: Iterable[str], task_id: str, plan_task_id: str, dispatched_by: str \| None, created_by: str \| None` | `TaskAssignment` | Assign a fresh task to an existing terminal dispatched worker. |
| [execution_graph/graph.py](execution_graph/graph.py#L1233) | `ExecutionGraph.report_task` | `task_id: str, reporter: str, status: str, summary: str, findings: Iterable[str], evidence: Iterable[str], artifacts: Iterable[str], open_questions: Iterable[str], recommended_next_action: str` | `TaskReport` | Accept a structured worker report without forwarding raw output. |
| [execution_graph/graph.py](execution_graph/graph.py#L1285) | `ExecutionGraph.wait_for_reports` | `task_ids: Iterable[str], timeout_seconds: float` | `list[TaskReport]` | Block until requested structured reports arrive or time expires. |
| [execution_graph/graph.py](execution_graph/graph.py#L1301) | `ExecutionGraph.dynamic_add_agent` | `agent_name: str, agent_instance: Agent, created_by: str \| None` | `str` | Register an Agent node while a graph run is active. |
| [execution_graph/graph.py](execution_graph/graph.py#L1331) | `ExecutionGraph.dynamic_remove_agent` | `agent_name: str` | `str` | Dynamically remove an agent and its edges during execution. |
| [execution_graph/graph.py](execution_graph/graph.py#L1358) | `ExecutionGraph.dynamic_add_connection` | `source: str, target: str` | `str` | Dynamically add a dependency edge during execution. |
| [execution_graph/graph.py](execution_graph/graph.py#L1388) | `ExecutionGraph.dynamic_remove_connection` | `source: str, target: str` | `str` | Remove one dependency edge while the graph is editable. |
| [execution_graph/graph.py](execution_graph/graph.py#L1408) | `ExecutionGraph.dynamic_set_mapper` | `agent_name: str, mode: str` | `str` | Set a safe declarative input aggregator on an Agent node. |
| [execution_graph/graph.py](execution_graph/graph.py#L1427) | `ExecutionGraph.dynamic_set_router` | `agent_name: str, targets: list[str]` | `str` | Set a declarative router selecting a fixed successor subset. |
| [execution_graph/graph.py](execution_graph/graph.py#L1450) | `ExecutionGraph._mapper_for_mode` | `mode: str` | `MapperFn` | Return the built-in mapper function for one persisted mode. |
| [execution_graph/graph.py](execution_graph/graph.py#L1473) | `ExecutionGraph._restore_declarative_mapper` | `agent_name: str, mode: str` | `None` | Install one persisted declarative mapper without emitting an event. |
| [execution_graph/graph.py](execution_graph/graph.py#L1488) | `ExecutionGraph._restore_declarative_router` | `agent_name: str, targets: list[str]` | `None` | Install one persisted fixed router without emitting an event. |
| [execution_graph/graph.py](execution_graph/graph.py#L1507) | `ExecutionGraph.dynamic_get_info` | `None` | `str` | Return the current graph state as a structured string. |
| [execution_graph/graph.py](execution_graph/graph.py#L1546) | `ExecutionGraph.run` | `message: str, max_rounds: int \| None, control: AgentRunControl \| None, target_agent: str \| None, entry_agent: str \| None` | `dict[str, Any]` | Execute the graph using dependency-driven concurrent scheduling. |
| [execution_graph/graph.py](execution_graph/graph.py#L1986) | `ExecutionGraph._activate` | `completed_agent: str, successors: Iterable[str], remaining_dependencies: dict[str, int], ready: deque[str]` | `None` | Decrement dependency counts and enqueue ready successors. |
| [execution_graph/graph.py](execution_graph/graph.py#L2012) | `ExecutionGraph._drain_dynamic_ready` | `ready: deque[str], remaining_dependencies: dict[str, int]` | `None` | Move explicitly dispatched workers into the local scheduler queue. |
| [execution_graph/graph.py](execution_graph/graph.py#L2054) | `ExecutionGraph._render_assignment` | `assignment: TaskAssignment` | `str` | Render one explicit task package without exposing raw peer output. |
| [execution_graph/graph.py](execution_graph/graph.py#L2073) | `ExecutionGraph._build_input` | `agent_name: str, initial_message: str, outputs: Mapping[str, Any]` | `str` | Build the input message for one ready agent. |
| [execution_graph/graph.py](execution_graph/graph.py#L2119) | `ExecutionGraph._output_to_text` | `output: Any` | `str` | Convert an arbitrary agent output into message text. |
| [execution_graph/graph.py](execution_graph/graph.py#L2130) | `ExecutionGraph._require_agent` | `agent_name: str` | `None` | Ensure that an agent name is registered. |
| [execution_graph/serialization.py](execution_graph/serialization.py#L24) | `default_agent_serializer` | `agent_name: str, agent: Agent` | `JsonObject` | Serialize a standard tool-free Agent into JSON-compatible config. |
| [execution_graph/serialization.py](execution_graph/serialization.py#L67) | `default_agent_resolver` | `agent_name: str, spec: JsonObject` | `Agent` | Recreate a standard tool-free Agent from a persisted specification. |
| [identity.py](identity.py#L10) | `AgentIdentity.__post_init__` | `None` | `Any` | Implement `AgentIdentity.__post_init__`. |
| [identity.py](identity.py#L18) | `AgentIdentity.to_json` | `None` | `Any` | Implement `AgentIdentity.to_json`. |
| [snapshots.py](snapshots.py#L42) | `GraphNodeView.to_json` | `None` | `JsonObject` | Return the wire form consumed by the graph projection. |
| [snapshots.py](snapshots.py#L63) | `GraphEdgeView.to_json` | `None` | `JsonObject` | Return the wire form consumed by the graph projection. |
| [snapshots.py](snapshots.py#L84) | `GraphNodeState.to_json` | `None` | `JsonObject` | Return the wire form consumed by the graph projection. |
| [snapshots.py](snapshots.py#L117) | `SwarmViewSnapshot.to_json` | `None` | `JsonObject` | Return the JSON-safe mapping accepted by the host projection. |
| [snapshots.py](snapshots.py#L154) | `GraphSpecNode.to_json` | `None` | `JsonObject` | Return the persisted node object. |
| [snapshots.py](snapshots.py#L171) | `GraphSpecEdge.to_json` | `None` | `JsonObject` | Return the persisted edge object. |
| [snapshots.py](snapshots.py#L183) | `GraphCallbackIds.to_json` | `None` | `JsonObject` | Return the persisted callback identifier object. |
| [snapshots.py](snapshots.py#L197) | `GraphDeclarativeCallbacks.to_json` | `None` | `JsonObject` | Return the persisted declarative callback object. |
| [snapshots.py](snapshots.py#L227) | `ExecutionGraphSnapshot.to_json` | `None` | `JsonObject` | Return the persisted graph document. |
| [snapshots.py](snapshots.py#L247) | `ExecutionGraphSnapshot.from_json` | `value: JsonValue` | `'ExecutionGraphSnapshot'` | Decode one persisted graph document. |
| [snapshots.py](snapshots.py#L309) | `_mapping` | `value: JsonValue, where: str` | `JsonObject` | Return one JSON object, rejecting any other value. |
| [snapshots.py](snapshots.py#L316) | `_sequence` | `value: JsonValue, where: str` | `list[JsonValue]` | Return one JSON array, rejecting any other value. |
| [snapshots.py](snapshots.py#L323) | `_text` | `value: JsonValue, where: str` | `str` | Return one JSON string, rejecting any other value. |
| [snapshots.py](snapshots.py#L330) | `_integer` | `value: JsonValue, where: str` | `int` | Return one JSON integer, rejecting booleans and floats. |
| [snapshots.py](snapshots.py#L337) | `_string_map` | `value: JsonValue, where: str` | `dict[str, str]` | Return a JSON object whose every value is a string. |
| [snapshots.py](snapshots.py#L343) | `_string_tuple_map` | `value: JsonValue, where: str` | `dict[str, tuple[str, ...]]` | Return a JSON object mapping string keys to arrays of strings. |
| [snapshots.py](snapshots.py#L355) | `_reject_unknown` | `value: JsonObject, allowed: set[str], where: str` | `None` | Reject fields the writer never emits for this schema version. |
| [snapshots.py](snapshots.py#L364) | `_spec_node` | `value: JsonValue, index: int` | `GraphSpecNode` | Decode one persisted node entry. |
| [snapshots.py](snapshots.py#L384) | `_spec_edge` | `value: JsonValue, index: int` | `GraphSpecEdge` | Decode one persisted edge entry. |
| [swarm.py](swarm.py#L68) | `AgentSwarm.add_agent` | `agent_name: str, agent_instance: Agent` | `bool` | Register an ``Agent`` instance as a graph vertex. |
| [swarm.py](swarm.py#L72) | `AgentSwarm.save` | `path: str \| Path, agent_serializer: Callable[[str, Agent], JsonObject] \| None, callback_serializer: CallbackSerializer \| None` | `Path` | Persist a quiescent Swarm through its execution-graph snapshot. |
| [swarm.py](swarm.py#L101) | `AgentSwarm.load` | `path: str \| Path, agent_resolver: AgentResolver \| None, callback_resolver: CallbackResolver \| None` | `'AgentSwarm'` | Restore a quiescent Swarm without exposing its private graph field. |
| [swarm.py](swarm.py#L130) | `AgentSwarm.add_routing_node` | `name: str, router: RouterFn` | `bool` | Register a lightweight non-LLM routing node. |
| [swarm.py](swarm.py#L134) | `AgentSwarm.remove_agent` | `agent_name: str` | `bool` | Remove a registered agent and every edge connected to it. |
| [swarm.py](swarm.py#L142) | `AgentSwarm.add_connection` | `source: str, target: str` | `bool` | Add a directed dependency edge from *source* to *target*. |
| [swarm.py](swarm.py#L146) | `AgentSwarm.add_split` | `source: str, targets: list[str]` | `None` | Broadcast one agent's output to multiple successors. |
| [swarm.py](swarm.py#L150) | `AgentSwarm.add_gather` | `sources: list[str], target: str, mapper: MapperFn \| None` | `None` | Make *target* depend on and aggregate outputs from *sources*. |
| [swarm.py](swarm.py#L163) | `AgentSwarm.set_mapper` | `agent_name: str, mapper: MapperFn` | `None` | Set a node-level mapper that converts predecessor outputs into the agent's input message. |
| [swarm.py](swarm.py#L172) | `AgentSwarm.set_router` | `agent_name: str, router: RouterFn` | `None` | Attach a post-completion router to an existing agent. |
| [swarm.py](swarm.py#L176) | `AgentSwarm.remove_router` | `agent_name: str` | `bool` | Remove a post-completion router from an agent. |
| [swarm.py](swarm.py#L184) | `AgentSwarm.set_agent_identity` | `agent_name: Any, **facts: Any` | `Any` | Implement `AgentSwarm.set_agent_identity`. |
| [swarm.py](swarm.py#L187) | `AgentSwarm.task_history_snapshot` | `None` | `Any` | Implement `AgentSwarm.task_history_snapshot`. |
| [swarm.py](swarm.py#L190) | `AgentSwarm.restore_task_history` | `snapshot: Any` | `Any` | Implement `AgentSwarm.restore_task_history`. |
| [swarm.py](swarm.py#L193) | `AgentSwarm.set_execution_id` | `execution_id: Any` | `Any` | Implement `AgentSwarm.set_execution_id`. |
| [swarm.py](swarm.py#L196) | `AgentSwarm.rollback_task` | `agent_name: str` | `dict[str, str]` | Implement `AgentSwarm.rollback_task`. |
| [swarm.py](swarm.py#L199) | `AgentSwarm.dynamic_add_agent` | `agent_name: str, agent_instance: Agent, created_by: str \| None` | `str` | Dynamically register an ``Agent`` instance during execution. |
| [swarm.py](swarm.py#L205) | `AgentSwarm.dispatch_task` | `agent_name: str, agent_instance: Agent, objective: str, handoff: str, reply_to: str, expected_artifacts: Iterable[str], task_id: str, plan_task_id: str, dispatched_by: str \| None, created_by: str \| None` | `TaskAssignment` | Create and immediately schedule a task-addressed subagent. |
| [swarm.py](swarm.py#L247) | `AgentSwarm.task_id_for_agent` | `agent_name: str` | `str` | Return the latest TaskBus assignment for a dispatched worker. |
| [swarm.py](swarm.py#L258) | `AgentSwarm.get_agent` | `agent_name: str` | `Agent \| None` | Return one restored or live Agent without exposing topology maps. |
| [swarm.py](swarm.py#L269) | `AgentSwarm.dispatched_agent_names` | `None` | `tuple[str, ...]` | Return worker identities that own TaskBus assignments. |
| [swarm.py](swarm.py#L278) | `AgentSwarm.redispatch_task` | `agent_name: str, objective: str, handoff: str, reply_to: str, expected_artifacts: Iterable[str], task_id: str, plan_task_id: str, dispatched_by: str \| None, created_by: str \| None` | `TaskAssignment` | Reactivate one terminal dispatched worker with a new task record. |
| [swarm.py](swarm.py#L316) | `AgentSwarm.report_task` | `task_id: str, reporter: str, status: str, summary: str, findings: Iterable[str], evidence: Iterable[str], artifacts: Iterable[str], open_questions: Iterable[str], recommended_next_action: str` | `TaskReport` | Submit one structured worker report to the assigned coordinator. |
| [swarm.py](swarm.py#L357) | `AgentSwarm.wait_for_reports` | `task_ids: Iterable[str], timeout_seconds: float` | `list[TaskReport]` | Wait for reports from explicitly dispatched subagent tasks. |
| [swarm.py](swarm.py#L373) | `AgentSwarm.dynamic_remove_agent` | `agent_name: str` | `str` | Dynamically remove an agent and its edges during execution. |
| [swarm.py](swarm.py#L377) | `AgentSwarm.dynamic_add_connection` | `source: str, target: str` | `str` | Dynamically add a dependency edge during execution. |
| [swarm.py](swarm.py#L381) | `AgentSwarm.dynamic_remove_connection` | `source: str, target: str` | `str` | Dynamically remove a dependency edge during execution. |
| [swarm.py](swarm.py#L385) | `AgentSwarm.dynamic_set_mapper` | `agent_name: str, mode: str` | `str` | Dynamically set a declarative predecessor-output mapper. |
| [swarm.py](swarm.py#L389) | `AgentSwarm.dynamic_set_router` | `agent_name: str, targets: list[str]` | `str` | Dynamically set a fixed successor router. |
| [swarm.py](swarm.py#L393) | `AgentSwarm.dynamic_get_info` | `None` | `str` | Return current graph state as a structured string. |
| [swarm.py](swarm.py#L401) | `AgentSwarm.add_hook` | `hook: ExecutionHook` | `None` | Register a hook that receives every :class:`ExecutionEvent`. |
| [swarm.py](swarm.py#L408) | `AgentSwarm.remove_hook` | `hook: ExecutionHook` | `bool` | Remove a hook previously forwarded to the execution graph. |
| [swarm.py](swarm.py#L419) | `AgentSwarm.view_snapshot` | `None` | `SwarmViewSnapshot` | Return a safe, UI-oriented snapshot of the active graph topology. |
| [swarm.py](swarm.py#L428) | `AgentSwarm.finalize_tasks` | `None` | `dict[str, str]` | Close unfinished dynamic tasks after any terminal run outcome. |
| [swarm.py](swarm.py#L440) | `AgentSwarm.request_shutdown` | `None` | `None` | Stop scheduling further runnable Agents in the active graph. |
| [swarm.py](swarm.py#L456) | `AgentSwarm._cumulative_usage` | `agent: object` | `object` | Return the Agent counter that survives across lifecycles. |
| [swarm.py](swarm.py#L470) | `AgentSwarm.total_usage` | `None` | `dict[str, int]` | Aggregate lifetime token usage across every registered Agent. |
| [swarm.py](swarm.py#L498) | `AgentSwarm.agent_usage` | `None` | `dict[str, dict[str, int]]` | Project token usage for every currently registered Agent. |
| [swarm.py](swarm.py#L532) | `AgentSwarm.run` | `message: str, max_rounds: int \| None, control: AgentRunControl \| None, target_agent: str \| None, entry_agent: str \| None` | `dict[str, Any]` | Execute the graph with an optional cooperative Agent control. |
| [task_bus.py](task_bus.py#L21) | `append_subagent_report_instruction` | `system_prompt: str` | `str` | Append the fixed terminal-report instruction to a subagent prompt. |
| [task_bus.py](task_bus.py#L100) | `TaskReport.as_dict` | `None` | `dict[str, Any]` | Return a JSON-ready representation of the structured report. |
| [task_bus.py](task_bus.py#L130) | `TaskBus.create_assignment` | `recipient: str, reply_to: str, objective: str, handoff: str, expected_artifacts: Iterable[str], task_id: str, plan_task_id: str, dispatched_by: str \| None, execution_id: str \| None` | `TaskAssignment` | Create and enqueue one immutable subagent work package. |
| [task_bus.py](task_bus.py#L186) | `TaskBus.claim_assignment` | `task_id: str` | `TaskAssignment` | Mark one queued assignment running and return its work package. |
| [task_bus.py](task_bus.py#L208) | `TaskBus.submit_report` | `task_id: str, reporter: str, status: str, summary: str, findings: Iterable[str], evidence: Iterable[str], artifacts: Iterable[str], open_questions: Iterable[str], recommended_next_action: str` | `TaskReport` | Close a task with a bounded report and deliver it to its inbox. |
| [task_bus.py](task_bus.py#L272) | `TaskBus.set_terminal_state` | `task_id: str, state: str` | `bool` | Close one unfinished assignment without manufacturing a report. |
| [task_bus.py](task_bus.py#L299) | `TaskBus.finalize_unfinished` | `running_state: str, queued_state: str` | `dict[str, str]` | Close every non-terminal assignment at an execution boundary. |
| [task_bus.py](task_bus.py#L343) | `TaskBus.fail_unreported_task` | `task_id: str, reporter: str, reason: str` | `TaskReport \| None` | Submit a failure report when a worker exits without reporting. |
| [task_bus.py](task_bus.py#L365) | `TaskBus.interrupt_task` | `task_id: str, reporter: str, reason: str` | `TaskReport \| None` | Deliver a structured interruption report for an unfinished task. |
| [task_bus.py](task_bus.py#L390) | `TaskBus.wait_for_reports` | `task_ids: Iterable[str], timeout_seconds: float` | `list[TaskReport]` | Wait until every requested task has delivered a structured report. |
| [task_bus.py](task_bus.py#L413) | `TaskBus.get_assignment` | `task_id: str` | `TaskAssignment` | Return one immutable task assignment. |
| [task_bus.py](task_bus.py#L431) | `TaskBus.task_states` | `None` | `dict[str, str]` | Return a point-in-time view of each task lifecycle state. |
| [task_bus.py](task_bus.py#L443) | `TaskBus.to_snapshot` | `None` | `JsonObject` | Return a JSON-compatible, point-in-time copy of TaskBus state. |
| [task_bus.py](task_bus.py#L469) | `TaskBus.from_snapshot` | `snapshot: JsonObject` | `'TaskBus'` | Restore a TaskBus from :meth:`to_snapshot` output. |
| [task_bus.py](task_bus.py#L558) | `TaskBus._normalize_items` | `values: Iterable[str]` | `tuple[str, ...]` | Normalize, bound, and freeze a report list field. |
| [task_bus.py](task_bus.py#L572) | `TaskBus._state_for_report_status` | `status: str` | `str` | Map an Agent-supplied report status to a canonical task terminal. |

## Class Map

| Source | Class | Constructor / field input types | Base(s) | Semantics |
|---|---|---|---|---|
| [execution_graph/errors.py](execution_graph/errors.py#L8) | `GraphPersistenceError` | `None` | `ValueError` | Raised when an ExecutionGraph cannot be safely saved or restored. |
| [execution_graph/errors.py](execution_graph/errors.py#L13) | `AgentFailure` | `agent_name: str, error: str, exception: Exception \| None` | `object` | Non-fatal marker placed in :meth:`ExecutionGraph.run` outputs when an Agent raises during execution. |
| [execution_graph/graph.py](execution_graph/graph.py#L136) | `ExecutionGraph` | `max_concurrency_agents: int` | `object` | Directed acyclic graph that schedules dependent agents concurrently. |
| [identity.py](identity.py#L5) | `AgentIdentity` | `origin: str, created_by: str \| None, participation: str` | `object` | Provide `AgentIdentity` behavior. |
| [snapshots.py](snapshots.py#L22) | `GraphNodeView` | `id: str, kind: str, dynamic: bool, parent: str \| None, origin: str, created_by: str \| None, participation: str, dispatched_by: str \| None, task_id: str \| None` | `object` | One node as a UI draws it. |
| [snapshots.py](snapshots.py#L56) | `GraphEdgeView` | `source: str, target: str, kind: str` | `object` | One directed dependency edge between two nodes. |
| [snapshots.py](snapshots.py#L69) | `GraphNodeState` | `state: str, message: str, updated_at: float, task_id: str \| None` | `object` | Current execution state of one node. |
| [snapshots.py](snapshots.py#L97) | `SwarmViewSnapshot` | `nodes: tuple[GraphNodeView, ...], edges: tuple[GraphEdgeView, ...], max_concurrency_agents: int, assignments: dict[str, str], task_states: dict[str, str], node_states: dict[str, GraphNodeState], tasks: tuple[JsonObject, ...]` | `object` | Point-in-time, JSON-safe view of one live execution graph. |
| [snapshots.py](snapshots.py#L137) | `GraphSpecNode` | `name: str, kind: str, spec: JsonObject \| None, identity: JsonObject \| None` | `object` | One node of a durable graph snapshot. |
| [snapshots.py](snapshots.py#L165) | `GraphSpecEdge` | `source: str, target: str` | `object` | One persisted dependency edge. |
| [snapshots.py](snapshots.py#L177) | `GraphCallbackIds` | `mappers: dict[str, str], routers: dict[str, str]` | `object` | Stable identifiers for custom mapper and router callbacks. |
| [snapshots.py](snapshots.py#L191) | `GraphDeclarativeCallbacks` | `mappers: dict[str, str], routers: dict[str, tuple[str, ...]]` | `object` | Declarative mapper modes and router target sets. |
| [snapshots.py](snapshots.py#L207) | `ExecutionGraphSnapshot` | `version: int, max_concurrency_agents: int, nodes: tuple[GraphSpecNode, ...], edges: tuple[GraphSpecEdge, ...], callbacks: GraphCallbackIds, declarative_callbacks: GraphDeclarativeCallbacks, router_scopes: dict[str, tuple[str, ...]], task_bus: JsonObject, task_by_agent: dict[str, str], task_by_id: dict[str, str]` | `object` | The complete durable representation of a quiescent execution graph. |
| [swarm.py](swarm.py#L28) | `AgentSwarm` | `max_concurrency_agents: int` | `object` | Orchestrate multiple agents through an execution graph. |
| [task_bus.py](task_bus.py#L40) | `TaskAssignment` | `id: str, recipient: str, reply_to: str, objective: str, handoff: str, expected_artifacts: tuple[str, ...], created_at: float, plan_task_id: str, dispatched_by: str \| None, execution_id: str \| None` | `object` | Immutable work package delivered to one subagent. |
| [task_bus.py](task_bus.py#L68) | `TaskReport` | `task_id: str, reporter: str, recipient: str, status: str, summary: str, findings: tuple[str, ...], evidence: tuple[str, ...], artifacts: tuple[str, ...], open_questions: tuple[str, ...], recommended_next_action: str, created_at: float` | `object` | Immutable, bounded result package returned to a coordinator inbox. |
| [task_bus.py](task_bus.py#L109) | `TaskBus` | `None` | `object` | Thread-safe task dispatcher and report mailbox for one execution graph. |

<!-- END GENERATED SYMBOL MAP -->
