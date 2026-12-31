# llmfetcher/LOCK_RELATION.md

- 父文档：[../LOCK_RELATION.md](../LOCK_RELATION.md)
- 范围：`llmfetcher/` 子树；状态 **updated**（v4 同步，静态阅读 + 逐条行号复核；未运行代码、未采样线程）。
- 本轮核对修订（v4）：工作树 HEAD `5c760dc`（本轮三个提交 `a1ca267`、`a1df811`、`5c760dc`）。本轮 llmfetcher 改动：**`context_handlers/base.py`**（L-01：删 `_backoff_outside_lock` → 新 `_backoff(delay)` 74-90，退避**不再**释放检查点锁）、**`context_handlers/linear/handler.py`**（新增 `committed_graph_checkpoint` 1216-1242，1216 起共加 28 行 → 其后行号 +28）、**`graph_memory/handler.py`**（新增 `stale_graph_generations` 64-97；GC 只删 canonical head 不可达的 generation，head 读不到就跳过清理）、**`fetcher_handlers/codex_app_server.py`**（L-02/03/04：新增 active-turn lease 与 connection generation，全文件重排、行号全部改写）、**`llmfetcher/lock_pool.py`**（L-05：私有哨兵 `_MISSING` 82，该文件 **≥79 行整体 +6**）。上一版基线为 HEAD `7232830` + v3 未提交改动。
- 本轮未改动、只复核行号的条目：`agent.termination`、`execution.control`、`tools.executor`、`fetch.streamQueue`、`graphMemory.store`（`graph_memory/graph_store.py` 本轮未改动）、`rag.manifest`、`tlb.metrics`、`tlb.tlb`、`tlb.agent`，以及 `swarm_module/` 全部条目（逐条见 [swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md)）。`lockPool`/`lockPool.guard` 只有行号 +6，语义未变。逐条结论见文末「行号复核」小节。
- 子文档：[context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md)、[swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md)
- 不纳入：`llmfetcher/tests/`、`llmfetcher/demo/`、`llmfetcher/docs/`。
- 测试（仅记录，不作为本文件的证据来源）：v3 轮协调者报告子模块 `cd llmfetcher && pytest tests` → **164 passed**；本轮（v4）源码里新增了 `tests/test_graph_generation_gc.py` 与 `tests/test_codex_app_server_handler.py` 的补充用例，但**本 agent 未运行任何测试**，也未据此推断无死锁或覆盖完整性。

## 同步模型

`llmfetcher/` 是 Agent 库：调度器线程（`ExecutionGraph.run`）通过 `ThreadPoolExecutor` 并行运行各 Agent（每个 Agent 在池线程里做模型/工具调用），上下文处理器用**按数据库路径**的检查点锁（池化句柄，底层每键一把 RLock）串行同一 SQLite 文件的写入，用 `BEGIN IMMEDIATE` 做跨进程串行。`llmfetcher/lock_pool.py`（`LockPool`/`PooledLock`）是本子树唯一的锁池设施：三条按 key 的锁家族（检查点、归档索引、图快照保存）都从它借句柄，空闲条目按 LRU 淘汰，持有或等待中的条目不淘汰。模型后端一侧，`fetcher_handlers/codex_app_server.py` 用三件同步设施约束一条共享 WebSocket：状态锁 `_lock`（68）、协议交换锁 `_exchange_lock`（72）与 active-turn lease（`_lease_condition` 78 + 裸 token `_lease_owner` 79）——**同一 handler 同时只允许一个 turn**，且每个 response 绑定它创建时的 connection generation（`_generation` 63）。

## 子域

| 子目录 | 文档 | 锁家族摘要 |
|---|---|---|
| `llmfetcher/context_handlers/` | [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md) | 检查点锁池（`LockPool` 有界池，v3）、检索索引锁池（同上）、SQLite 写事务 |
| `llmfetcher/swarm_module/` | [swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md) | 执行图拓扑锁、钩子表锁、保存锁池（`LockPool` 有界池，v3）、Agent 线程池、TaskBus 条件变量 |

`llmfetcher/lock_pool.py` 位于本层根目录，无独立子文档：其锁家族（`llmfetcher.lockPool`、`llmfetcher.lockPool.guard`）由本文件记录；三条被池化的家族分别在 [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md)（`llmfetcher.context.checkpoint`、`llmfetcher.context.retrievedIndex`）与 [swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md)（`llmfetcher.swarm.graph.save`）记录。

## 本地清单

| Lock ID | 定义 | 原语 | 实例范围 / 键 | 生命周期 | 证据 |
|---|---|---|---|---|---|
| `llmfetcher.lockPool` | `lock_pool.py:95`（`LockPool`）、`91`（`_Entry.lock`，每键一把 `RLock`）、`208`（`PooledLock` 句柄，代理该 RLock）、`82`（私有哨兵 `_MISSING`，v4 新增） | RLock（每键）+ 句柄代理（`__enter__`/`acquire`/`release`/`_is_owned`/`_release_save`/`_acquire_restore`/`__getattr__`） | **3 个模块级池实例**（构造点数，不是运行时条目数）：`context_handlers.checkpoint_locks`（`context_handlers/base.py:31`）、`context_handlers.index_locks`（`context_handlers/retrieved.py:62`）、`execution_graph.save_locks`（`swarm_module/execution_graph/graph.py:119`）；键由借用方归一化 | 进程生命周期（模块级）；**空闲条目按 LRU 淘汰**，上限默认 256（`lock_pool.py:52`）、env `LLMFETCHER_LOCK_POOL_LIMIT`（`lock_pool.py:55`）经 `pool_limit`（58-76）在池构造时读一次（113）；`pins > 0`（持有或等待中）的条目不淘汰 | observed（构造点与策略）/ inferred（运行时条目数与淘汰频次未测） |
| `llmfetcher.lockPool.guard` | `lock_pool.py:116`（`LockPool._guard`，每池一把 `RLock`） | RLock（**叶子**） | 每 `LockPool` 一把 → 3 个池实例 = 3 把（静态构造点数；未测运行时实例数） | 池生命周期（模块级 → 进程） | observed |
| `llmfetcher.agent.termination` | `agent/core.py::_termination_lock`（212）+ `_completion_requested`（209）、`_stop_turn_requested`（210） | Lock + Event ×2 | 每 Agent 实例 | Agent 生命周期；每次调用前 clear（1216-1217） | observed |
| `llmfetcher.execution.control` | `execution/control.py::_lock`（58）+ `_stop_changed`（59）、`_force_changed`（60）、`_steers`（63） | RLock + Event ×2 + `queue.Queue` | 每 ExecutionController | 每次运行 | observed |
| `llmfetcher.tools.executor` | `tool_executor.py::execute` 内局部 `lock`（195）+ `ThreadPoolExecutor`（202） | Lock + 线程池 | 每次工具批处理 | 批处理结束 `shutdown`（275） | observed |
| `llmfetcher.fetch.streamQueue` | `fetcher_handlers/onnxruntime.py:385,405`；`openvino.py:151,170` | `queue.Queue(maxsize=10)` + 守护线程 | 每次流式请求 | 请求生命周期 | observed |
| `llmfetcher.codex.appServer` | `fetcher_handlers/codex_app_server.py:68`（`_lock`）；字段 `_socket` 56、`_thread_id` 57、`_next_id` 58、`_generation` 63 | RLock（**状态锁**，短临界区） | 每客户端（每 handler 实例） | 进程/连接生命周期 | observed（v4 行号重核） |
| `llmfetcher.codex.exchange` | `fetcher_handlers/codex_app_server.py:72`（`_exchange_lock`） | RLock（**协议/交换锁**） | 每客户端 | 进程/连接生命周期 | observed（v2 新增，v4 行号重核） |
| `llmfetcher.codex.turnLease` | `fetcher_handlers/codex_app_server.py:78`（`_lease_condition`，`threading.Condition`，自带一把 RLock）+ `79`（`_lease_owner`，裸 token `object()`）；获取 `_acquire_turn_lease` 83-90、释放 `_release_turn_lease` 92-106 | `Condition` + **裸 token 所有权**（不是互斥锁：条件锁只在读/写 `_lease_owner` 的 86-89、100-106 内持有，**不跨 `recv` 或 `yield`**） | 每 handler 一个「活动 turn」→ 每客户端 | 进程/连接生命周期；`close()` 无条件清空（433），`weakref.finalize` 兜底（316） | observed（v4 新增） |
| `llmfetcher.graphMemory.store` | `graph_memory/graph_store.py:123` | RLock | 每 store | 进程生命周期 | observed |
| `llmfetcher.rag.manifest` | `rag_module/knowledge/manifest_store.py:35` | RLock | 每 store | 进程生命周期 | observed |
| `llmfetcher.tlb.metrics` | `rag_module_tlb/core.py:237`（类级 `_METRICS_LOCK`，计数表 `_METRICS` 在 238） | Lock | 进程单例（类属性，跨所有 `TLBRAGHandler` 实例） | 进程生命周期 | observed |
| `llmfetcher.tlb.tlb` | `rag_module_tlb/core.py:257`（`_tlb_lock`，字典 `self.tlb` 在 256） | Lock | 每检索器 | 进程生命周期 | observed |
| `llmfetcher.tlb.agent` | `rag_module_tlb/core.py:261-263`（`_agent_slots`） | **BoundedSemaphore**（并发配额，v1 的 `_agent_lock` 已删除） | 每检索器；上限 `max(1, int(max_concurrent_workers))`（262），默认 `DEFAULT_WORKER_CONCURRENCY = 1`（235） | 进程生命周期 | observed |

### `llmfetcher.lockPool`

- 作用：把「每个 key 一把进程内互斥锁」的旧实现（模块级只增不减的 dict + 模块级 guard）换成有界池（`lock_pool.py:1-42` 自述）。`borrow(key)`（`lock_pool.py:140-151`）只返回句柄，不建条目、不 pin；条目在首次 `__enter__` 时解析并 pin（153-165）。
- 池守卫只保护 `_entries`（`OrderedDict`，`lock_pool.py:117`）与 `_evicted`（118）：块见 132-133（`size`）、137-138（`pinned`）、153-165（`_pin`）、167-176（`_unpin`）、180-188（`_resolve`）、190-205（`_prune`）。块内无文件 I/O、无等待、不取任何池化互斥锁（observed）。
- pin 记账（`_Entry`：`lock` 91、`pins` 92）：`__enter__`/`acquire` **先 pin 再等锁**（241-243、263-265），`release`/`__exit__` **先释锁再 unpin**（347-357）→ 线程持有或等待期间 `pins >= 1`（observed 代码结构）。
- 淘汰策略（190-205）：`while len(_entries) > _limit` 取**第一个 `pins == 0`** 的候选删除并 `_evicted += 1`；没有候选就 `return`（202-203，判定用私有哨兵 `_MISSING`）→ **上限不是硬上界**，全部条目都在用或等待时会超限。`_pin`（161-164）先 `pins += 1` 再 `_prune`，刚 pin 的条目不会被自己淘汰。
- v4 哨兵（`5c760dc`）：`_MISSING = object()`（`lock_pool.py:82`，注释 79-81 说明理由——`None` 是合法且可哈希的 key，若池里真持有 `None` 键，用 `None` 当「没找到」的哨兵会让淘汰永久停摆）。pin / 淘汰 / 超限语义未变（observed）。
- 互斥保持（inferred，基于上述 observed 结构）：只有 `pins == 0` 的条目被删，而任何正在持有或等待某 key 的线程都把该条目 pin 住，且 `__enter__` 每次都重新解析 key → 同一 key 在任一时刻至多一把互斥锁在用；条目被淘汰后的 key 重新借用时得到新 `RLock`，彼时旧条目确无使用者（`lock_pool.py:20-26` 自述同一论证）。这不是运行期验证。
- 外边界：`angelus/lock_pool.py` 是同一契约的另一份独立副本（其 env 为 `ANGELUS_LOCK_POOL_LIMIT`）；两侧不共享池、不共享条目，两份实现未逐行比对（unresolved）。

### `llmfetcher.lockPool.guard`

- 叶子守卫：`_pin`/`_unpin`/`_resolve`/`_prune` 只在 `with self._guard:` 内做 `OrderedDict` 与计数操作；`entry.lock.acquire()`（`lock_pool.py:243,265`）与 `entry.lock.release()`（355）都在守卫块之外（observed）。
- 顺序恒为「池化互斥锁 → guard」（同键重入时的 `_pin`、`release` 之后的 `_unpin`、以及 `_is_owned`/`_release_save` 经 `_resolve`/`_pin` 时的取守卫），反向未见 → 等待某 key 的互斥锁不会挡住其它线程查池（`lock_pool.py:33-37` 自述）。
- 等待语义：`__enter__` 的 `acquire()`（243）无超时（默认 `blocking=True, timeout=-1`）；本子树三处家族都用 `with` 句柄。等待期间条目被 pin 住，不会被淘汰。

### `llmfetcher.agent.termination`
- 保护：`_stop_turn_requested` 的置位与读取、终态修订计数（`with self._termination_lock:` 于 282、1218、1807）。
- 写点：`269`（`_completion_requested.set()`，在锁外）、`282-284`（锁内 reset/set）；`1216-1217` 每次调用前 clear。
- 读点：`1793`（`_completion_requested.is_set()`，锁外）、`1806-1807`（锁内读 `_stop_turn_requested`）。
- 原语是非可重入 `Lock`；若置位路径回调回本对象会自锁 → 未观察到，unresolved。

### `llmfetcher.execution.control`
- 保护：停止/强制停止状态（`_stop_changed`、`_force_changed`）与 steer 队列（`_steers`）。
- 锁内动作（68、94、137、150）只读写字段与置位事件；`_stop_changed.wait(timeout)`（164）与 `_steers.get_nowait()`（204）在锁外。
- `force_stopped` 属性返回 Event（177-183）供 provider I/O 轮询/等待。

### `llmfetcher.tools.executor`
- 局部 `lock`（195）保护结果收集（222、231、254）；`ThreadPoolExecutor(max_workers=self._max_concurrency)`（202）提交每个 handler（237）。
- 等待：`wait(...)`（242，`FIRST_COMPLETED` 语义见 6 行导入）；`shutdown(wait=not force_cancelled, cancel_futures=force_cancelled)`（275）。
- 未观察到持 `lock` 做 `future.result()`（`wait` 在锁外，observed）。

### `llmfetcher.fetch.streamQueue`
- 每请求一个 `Queue(maxsize=10)` + 守护线程；队列满时生产者阻塞（有界背压）→ 阻塞边而非锁边。

## 跨子域关系（本文件是 llmfetcher 内的权威记录）

| From | Relation | To | 条件 | 源码 | 等级 |
|---|---|---|---|---|---|
| `llmfetcher.swarm.graph.executor` | call → acquire（池线程内） | `llmfetcher.agent.termination` | Agent 在池线程上执行，进入 Agent 代码后取自己的锁；图锁此时未持有 | `graph.py:1859,1988`；`agent/core.py:209-212` | observed（无嵌套图锁） |
| `llmfetcher.execution.control` | signal → Event | `llmfetcher.agent.termination` | stop/force 事件被 Agent 轮次边界读取 | `execution/control.py:59-60,101-103`；`agent/core.py:1793-1807` | observed |
| `llmfetcher.agent.termination` | （未确认）acquire-while-held | `llmfetcher.context.checkpoint` | Agent 调用上下文处理器时是否已持终止锁：未观察到持锁调用 | `agent/core.py:282,1218,1807` | unresolved |
| `llmfetcher.swarm.graph.hooks` | callback → acquire | `angelus.app.execution.checkpoint` 等 | 钩子在 `_hooks_lock` 释放后同步调用（跨子域，权威记录在根文档）；**除 `graph.py:1402` 外**调用方均不持拓扑锁 | `graph.py:605-634,1383-1403` | observed（根文档） |
| `llmfetcher.codex.turnLease` | wait-for（**不是**持锁等待） | 自身（同 handler 的下一个 turn） | 第二个并发 `create_completion` 在 `_lease_condition.wait()`（88）上等待，**不持任何其它锁**（lease 在 297 取得，早于 299 的 `with self._exchange_lock`）；释放方为 `_consume` 的 `finally`（357）、`create_completion` 的异常分支（311）、response 被回收时的 `weakref.finalize`（316）与 `close()`（433） | `fetcher_handlers/codex_app_server.py:83-106,297-317,354-357,433` | observed |
| `llmfetcher.codex.turnLease` | signal → Condition | 自身 | `_release_turn_lease` 在条件锁内 `notify_all()`（106）唤醒等待者；`close()` 走 token=None 分支（433 → 96-98 注释、100-106） | `fetcher_handlers/codex_app_server.py:100-106,433` | observed |

## 顺序约束

| 等级 | 规则 | 依据 |
|---|---|---|
| observed | 执行图锁不跨模型/工具调用持有；**除 `graph.py:1402` 外**，其余 20 个 `self._emit(` 调用点均在拓扑锁外（observed，缩进核对；1402 在 `dynamic_remove_agent` 的 `with self._topology_lock:`（1383）块内，缩进 12 > 8）；v3 里 `graph.py` 行号整体 +5，逐条新行号见 [swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md) | `graph.py:594-595` 注释；`graph.py:1383-1403` |
| observed | `池化互斥锁 → lockPool.guard`（守卫是叶子：`_guard` 块内只做 dict 与计数，`entry.lock.acquire()`/`release()` 都在块外）；反向未见 | `lock_pool.py:132-205`（守卫块）、`241-248,263-273,347-357`（锁操作在守卫外）、模块自述 33-37 |
| observed | `checkpoint_lock → SQLite 写事务（BEGIN IMMEDIATE）` | `context_handlers/storage.py:482,496,593,602`；`context_handlers/durable.py:253-254`（统一写入口 `_write_transaction`；`initialize` 走 267） |
| observed | `codex.exchange → codex.appServer`（协议锁内只取状态锁，反向未见）；`codex.turnLease` 与这两把锁**无嵌套**（条件锁块 86-89 / 100-106 内只有 token 操作，lease 在 297 取得、早于 299 的交换锁） | `fetcher_handlers/codex_app_server.py:303-304,337-346`（交换锁内的状态锁块）、`86-89,100-106`（lease 块） |
| observed | `tlb.agent → tlb.metrics`（配额内 `_run_worker` 的异常分支 554 取 `_METRICS_LOCK`） | `rag_module_tlb/core.py:480-481,554-555` |
| unresolved | `agent.termination` 与 `context.checkpoint` 是否存在嵌套 | 未找到持锁调用上下文处理器的路径 |
| observed | `checkpoint_lock` 全程持有一次跨文件提交：退避 `time.sleep` 不再释放锁（v4；旧 `_release_save` 路径已删除） | `context_handlers/base.py:74-90,126-134`；子文档 [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md) |

## 风险 / 覆盖

| 风险 | 说明 | 等级 |
|---|---|---|
| `agent.termination`、`tlb.metrics`、`tlb.tlb` 为非可重入 `Lock` | 重入即自锁；未见显式重入路径 | observed（原语）/ unresolved（重入路径） |
| `tlb.agent` 是 `BoundedSemaphore`（默认 1）而非互斥锁 | 同线程重入 `retrieve` 会耗尽配额自锁；over-release 会抛 `ValueError`（`with` 保证配对）。全 worktree 扫描未见任何调用点传入 `max_concurrent_workers`（observed）→ 运行时上限实际恒为 1 | observed（原语与调用点）/ inferred（重入后果） |
| `codex.exchange` 仍是「约定式」覆盖（v4 未加断言） | `_send`（187-189）/`_recv`（211-225）自身不加锁，只校验 connection generation（`_connected_socket` 178-185）；现有调用点全部落在交换锁内：`_send` 4 处（194、209、240、309）、`_recv` 2 处（196、336）。新增第三类直接调用仍会破坏「一次交换独占」 | observed（结构）/ inferred（后果） |
| `codex` 多路复用串线（v4 已修，登记为不变量） | 旧实现只有「每次 recv 一次取放」的交换锁：两个并发 turn 会在共享 socket 上交错，`turn/completed`/usage 这类无 id 的 notification 会被折叠进当时正在消费的 response。v4 新增 active-turn lease（78-79、83-106）：一个 turn 从 `turn/start` 到响应消费结束独占 handler；token 是 `object()`，`_release_turn_lease` 只清自己持有的 token（103-104），因此旧 turn 迟到的释放不会清掉新 turn 的 lease | observed（结构与不变量）/ inferred（长流式响应会串行化后续请求——设计取舍） |
| `close()` 会无条件摘掉 lease | `close()`（420-438）在状态锁内 bump generation（429）后，于 433 调 `_release_turn_lease(None)`，即使当前 turn 仍在流式消费也立即放行等待者（注释 430-432：宁可让等待者重连，也不让它堵在一个注定失败的 turn 后面）。被摘掉的旧 turn 随后在 336 的 `_recv` 因 generation 不匹配抛错（183-184），其 `finally`（357）的释放因 token 不匹配成为 no-op | observed（结构） |
| lease 的兜底释放依赖 GC | `weakref.finalize(response, self._release_turn_lease, lease)`（316）保证「无人消费的 response」不会永久占住 lease；finalize 持有绑定方法，因此会延长 handler 存活（inferred）。GC 时机不确定 → 被放弃的 response 在回收前仍占 lease（未测，unresolved） | observed（结构）/ unresolved（回收时机） |
| `_connect` 与 `close()` 的竞态（v4 已修） | 发布 socket 与自增 generation 在同一个状态锁块（136-142）；若 `close()` 在 `connect()`（124-129）期间 bump 了 generation，新 socket 不会被发布而是被关掉（143-148）并抛 `CodexAppServerError` | observed |
| `context.checkpoint` 退避在锁内（v4 取舍） | `replace_checkpoint` 的退避不再释放锁（`context_handlers/base.py:74-90`）→ 最坏持锁 +0.75 s；换来「跨文件提交不被击穿」不变量。L-01 的原始损坏路径（GC 删掉数据库仍引用的更新 generation）与跨进程残留窗口见子文档 [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md) | observed（子文档） |
| 每 Agent / 每请求的锁数量随并发变化 | 未测量运行时实例数 | observed（无计数结论） |
| `context_handlers` 在检查点锁内执行 `BEGIN IMMEDIATE` + commit | 长写事务持锁；等待上限现由常量统一：例行写 5000 ms（`context_handlers/durable.py:19`；`context_handlers/storage.py:22-25` 导入同一常量，使用点 490、598），`initialize`/`reconcile` 走 30000 ms（`context_handlers/durable.py:20`） | observed（子文档） |
| 已检查无同步原语 | `llmfetcher/execution/*` 其余文件（除 `control.py`）未发现锁构造点 | observed（扫描） |
| `lockPool` 的互斥保持依赖「先 pin 再等锁」 | `__enter__`/`acquire` 先 `_pin`（`lock_pool.py:241,263`）再 `entry.lock.acquire()`（243、265）；`release` 先 `entry.lock.release()`（355）再 `_unpin`（357）；`_prune`（190-205）只删 `pins == 0` 的条目 | observed（代码结构）/ inferred（互斥结论，非运行期验证） |
| 绕过句柄直接用底层 `RLock` 会破坏上一条 | `current_lock()`（`lock_pool.py:279-292`）只供检视；若直接对返回的 `RLock` 加锁而不经句柄，该条目 `pins == 0` 可被淘汰 → 同一 key 出现两把互斥锁。全 llmfetcher 扫描**未见**这种用法 | observed（禁止约定，未发现违反）/ unresolved（将来违反） |
| 池上限不是硬上界 | `_prune` 找不到空闲候选即 `return`（`lock_pool.py:202-203`）；全部条目都在用或等待时池会超过 `limit`（有意取舍：互斥优先于内存）。默认 256（52）、env `LLMFETCHER_LOCK_POOL_LIMIT`（55） | observed（结构）/ unresolved（实际峰值未测） |
| 检视动作会临时给池加条目 | 句柄未被本线程持有时，`_is_owned()`/`current_lock()`/`__getattr__` 经 `_resolve`（`lock_pool.py:292` → 180-188）为该 key 建一条 `pins == 0` 的条目并触发一次 `_prune` | observed |
| 句柄身份 ≠ 锁身份 | `borrow()` 每次返回新 `PooledLock`（`lock_pool.py:140-151,225-228`）；不能用句柄 `is` 比较锁身份。三处家族每次调用都借新句柄（`context_handlers/base.py:67`、`context_handlers/retrieved.py:76`、`swarm_module/execution_graph/graph.py:138`），无缓存句柄（observed） | observed |
| `lock_pool.py` 自述引用了 angelus 侧名字 | `lock_pool.py:13,30` 的 docstring 举例 `document_write_lock(path)`，该函数在 llmfetcher 中不存在（全仓扫描）→ 纯文档瑕疵，无运行时影响 | observed |
| 两份独立副本 | `llmfetcher/lock_pool.py` 与 `angelus/lock_pool.py` 是同一契约的两份实现（`lock_pool.py:39-41` 声明 llmfetcher 不 import angelus）；env 名不同、池与条目互不共享 | observed（边界）/ unresolved（逐行一致性未比对） |

## 临界区与锁粒度

- 本轮（v4 同步）对象：`fetcher_handlers/codex_app_server.py`（整文件重写：状态锁/交换锁行号与块全变、新增 `llmfetcher.codex.turnLease`）、`lock_pool.py`（`_MISSING` 哨兵，≥79 行 +6）、`graph_memory/handler.py` 与 `context_handlers/base.py`（检查点锁语义，明细写在其子文档）。v3 的改动对象是 `lock_pool.py` 新增、`graph_memory/graph_store.py` 的类型注释。其余文件（`agent/core.py`、`execution/control.py`、`tool_executor.py`、`fetcher_handlers/onnxruntime.py`、`fetcher_handlers/openvino.py`、`rag_module/knowledge/manifest_store.py`、`rag_module_tlb/core.py`、`graph_memory/graph_store.py`）本轮未改动，按「未改动 → 复核行号」处理。
- 方法：静态阅读 + 按缩进计算的 `with` 块范围（未运行代码、未采样线程、未做线程转储）。跨度一律写作「`with` 起始行-块末行」，块末行 = 缩进仍大于 `with` 的最后一行；只含 1 条语句的块就写 1 行跨度。
- **本区不作运行时结论**：不给出实例数、持锁时长或吞吐，也不声称无死锁。
- 「粒度评估」只用三档：紧凑 / 偏大（锁内含 CPU 重活或 O(n) 拷贝）/ 含阻塞风险（锁内有 I/O、等待或 join）。`proposed` 只是建议，本次不改任何 `.py`。

| Lock ID | 受保护状态 | 获取点 | 临界区跨度 | 锁内 I/O 或阻塞 | 粒度评估 | 证据 |
|---|---|---|---|---|---|---|
| `llmfetcher.lockPool` | 每键 `_Entry.lock`（`lock_pool.py:91`）+ `pins`（92）；互斥粒度由借用方决定 | 三家族经句柄进入：`__enter__` 240-248、`acquire` 253-273、`release` 275-277 → `_release_one` 347-357 | 243-246（等锁）、265-271、355-357（释锁）；真实临界区 = 各家族自己的 `with` 块 | **有**：`entry.lock.acquire()`（243、265）可无超时等待；等待期间**不持**池守卫 | 原语层，无 I/O | observed |
| `llmfetcher.lockPool.guard` | `_entries`（`lock_pool.py:117`）、`_evicted`（118） | 132, 137, 154, 168, 180 | 132-133, 137-138, 153-165, 167-176, 180-188 | 无（块内只有 `OrderedDict`/计数操作 + `_prune`） | 紧凑（`_prune` 为 O(n) 扫描，n = 池条目数） | observed |
| `llmfetcher.agent.termination` | `_stop_turn_reason`（`agent/core.py:211`）——锁只保护这一个 str 字段 | 282, 1218, 1807 | 282-283, 1218-1219, 1807-1808 | 无（283 仅 `str.strip()`） | 紧凑；覆盖面窄于「终止协议」命名 | observed |
| `llmfetcher.execution.control` | `_request`（`execution/control.py:61`）、`_cancellers`（62） | 68, 94, 137, 150 | 68-69, 94-105, 137-140, 150-151 | 无（100 的 `time.time()` 不阻塞；取消回调 110-114 在锁外） | 紧凑 | observed |
| `llmfetcher.tools.executor` | `results`/`durations`/`statuses`/`started_indexes`（`tool_executor.py:191-194`） | 222, 231, 254 | 222-223, 231-234, 254-260 | 无（`wait` 242-246、`future.cancel` 253、`handler(**kwargs)` 227、`shutdown` 275 都在锁外） | 紧凑 | observed |
| `llmfetcher.fetch.streamQueue` | 有界缓冲 `Queue(maxsize=10)`（`fetcher_handlers/onnxruntime.py:385`；`fetcher_handlers/openvino.py:151`） | onnxruntime 399,401,403（put）、409（get）；openvino 159,166,168（put）、174（get） | 无显式互斥块（队列内部锁只覆盖单次 put/get） | **有**：满队列 `put(block=True)` 等待消费者；空队列 `get()`（409、174）无超时 | 有界背压（阻塞边，非持锁阻塞） | observed |
| `llmfetcher.codex.appServer` | `_socket`/`_thread_id`/`_next_id`/`_generation`（`fetcher_handlers/codex_app_server.py:56-58,63`）+ `CodexAppServerResponse` 累积字段（33-38） | 112, 136, 164, 178, 256, 276, 303, 331, 337, 426 | 112-115, 136-142, 164-166, 178-180, 256-258, 276-277, 303-304, 331-333, 337-346, 426-429 | **无**：最长块 337-346 内只调 `_apply_turn_message`（359-395，纯 CPU）；`socket.recv`（214）、`socket.send`（189）、`connect`（124-129）、`socket.close`（436）全在状态锁之外 | 紧凑（状态锁） | observed |
| `llmfetcher.codex.exchange` | 「一次 JSON-RPC id 交换不得交错」（`create_completion` 的握手 + `turn/start`；`_consume` 每次 recv） | 299, 335 | 299-309, 335-351 | **有（设计使然）**：`connect(open_timeout/close_timeout)`（124-129）、`socket.send`（189）、`socket.recv(timeout)`（214；`except TypeError` 回落到无 timeout 的 `recv()` 216）；`yield chunk`（353）在锁外 | **含阻塞风险**（协议串行的必要代价） | observed |
| `llmfetcher.codex.turnLease` | 「同一 handler 同时只有一个 turn」（`_lease_owner`，`fetcher_handlers/codex_app_server.py:79`） | `_acquire_turn_lease` 86（块 86-89）、`_release_turn_lease` 100（块 100-106）；调用点 297、311、357、433 | 86-89（等 lease）、100-106（释放 + `notify_all`）；**无 I/O**，也不跨 `recv`/`yield` | **有**：`_lease_condition.wait()`（88）无超时等待另一个 turn 结束；等待时**不持**交换锁与状态锁 | 条件变量（不是互斥锁）；等锁期间无阻塞 I/O | observed |
| `llmfetcher.graphMemory.store` | `nodes`（`graph_memory/graph_store.py:117`）、`_edges`（120）、`communities`（121）、`next_id`（122） | 148, 252, 317, 331, 345, 498 | 148-180, 252-276, 317-320, 331-340, 345-355, 498-502 | 无 | 紧凑到中等（`_find_same_as` 线性扫描、`list(self._edges.items())` 全表拷贝在锁内）；加锁点结构与行号均未变（v4 该文件未改动；v3 的 +1 已计入） | observed |
| `llmfetcher.rag.manifest` | `self.meta`（`rag_module/knowledge/manifest_store.py:34`） | 113 | 113-141 | **有**：`mkdir`（131）、`mkstemp`（132）、`json.dump`+`flush`+`fsync`（134-137）、`os.replace`（138）、`unlink`（141） | **偏大 / 含阻塞风险** | observed |
| `llmfetcher.tlb.metrics` | 类级 `_METRICS` 计数表（`rag_module_tlb/core.py:238`） | 420, 456, 476, 554, 662, 669, 680, 687, 698, 705 | 420-421, 456-457, 476-477, 554-555, 662-663, 669-670, 680-681, 687-688, 698-699, 705-706 | 无 | 紧凑 | observed |
| `llmfetcher.tlb.tlb` | `self.tlb` 缓存字典（`rag_module_tlb/core.py:256`） | 318, 331, 343, 357, 449, 503, 660, 667, 678, 685, 696, 703 | 318-319, 331-333, 343-345, 357-374, 449-450, 503-504, 660-661, 667-668, 678-679, 685-686, 696-697, 703-704 | 无（临时文件写入/替换 377-384、`resolve_inside_root` 658、`is_file` 666、`stat` 674、`read_bytes`+sha256 694 都在锁外） | 紧凑（357-374 为 O(n) 快照） | observed |
| `llmfetcher.tlb.agent` | worker **并发配额**（`rag_module_tlb/core.py:261-263`，默认 1）——不保护任何共享字段 | 480 | 480-481（块内 1 行调用，真实跨度 = `_run_worker`（513-581）整段） | **有**：`worker.run`（552）含模型与工具调用；`Agent` 构造（542-548）、`clear_context`（562）、`json.loads`（569）、`_validate_tlb_result`（576）、`_apply_trace_corrections`（579）也在块内 | **含阻塞风险（整轮模型调用）／配额语义** | observed |

### `llmfetcher.agent.termination`

- 受保护状态 / 不变量：只有 `_stop_turn_reason`（`agent/core.py:211`）一个字段。282-283 写 reason、1218-1219 复位、1807-1808 读 reason；保证「读到的是某一次完整写入」，**不**保证 reason 与 `_stop_turn_requested` 的原子组合。
- 获取点与跨度（列全）：282-283、1218-1219、1807-1808，各含 1 条语句。原语是非可重入 `Lock`（212）。
- 锁内 I/O 或阻塞：无。相关事件全部在锁外：`_completion_requested.set()`（269）、`_stop_turn_requested.set()`（284）、复位（1216-1217）、`is_set()` 判读（1793、1806）。
- 异常与取消路径：三处都是 `with` + 单语句，异常必释放，无补偿逻辑；`request_turn_stop`（271-284）是「锁内写 reason → 锁外置 Event」，两者之间若异常，reason 已写入而 Event 未置位（observed 代码结构，后果 inferred）。
- 嵌套获取：无。三个块内除 `str.strip()` 外没有函数调用，不存在重入或跨锁。
- 粒度评估：紧凑，已是该字段的最小临界区；问题是**锁的范围窄于命名暗示的协议**——`_termination_lock` 实际不覆盖两个 Event。
- 建议（proposed）：不要缩小。若要让锁名与语义一致，方向是把 reason 与请求状态合成一个不可变对象，在锁内一次性交换引用（读侧 1793/1806 改读同一引用），等价性：读侧目前也是「先看 Event 再看 reason」，改后语义不变；风险：写侧（271-284、1216-1219）与读侧（1793-1808）都要改，本轮不动。

### `llmfetcher.execution.control`

- 受保护状态 / 不变量：`_request`（`execution/control.py:61`）与 `_cancellers`（62）。不变量：`_request` 单调升级（GRACEFUL → FORCE，96-99 的 `must_upgrade`）；`_cancellers` 的键为 uuid token（135）。
- 获取点与跨度（列全）：68-69（`stop_request` 属性读）、94-105（`request_stop` 判定/写入/置位事件/104 复制回调元组）、137-140（`register_force_canceller`）、150-151（`unregister` 闭包）。
- 锁内 I/O 或阻塞：**无**。定向回答已记录的 unresolved (3)：`_stop_changed.wait(timeout)`（164）位于 `wait_for_stop`（155-166），该函数体内**没有任何 `with self._lock:`**，最早在 166 调 `stop_request` 属性时才取锁（68）；steer 的 `self._steers.put(message)`（193）与 `get_nowait()`（204）同样在锁外，且 `queue.Queue()`（63）未设 maxsize → put 不阻塞（observed）。
- 异常与取消路径：`with` 保障释放；取消回调在 104 于锁内复制元组、110-114 于锁外调用，回调里的 `unregister()`（148-153）因此不会嵌套取锁。
- 嵌套获取：无（observed）。
- 粒度评估：紧凑；是本仓库「持锁只做内存写、阻塞与回调全部移到锁外」的范式。
- 建议（proposed）：无需缩小。可选微调是把 100 的 `time.time()` 提到锁外，但会失去「请求时间戳与升级判定同序」这一弱不变量，收益可忽略 → 不建议改。

### `llmfetcher.tools.executor`

- 受保护状态 / 不变量：`results`/`durations`/`statuses`（`tool_executor.py:191-193`）与 `started_indexes`（194）。不变量：`statuses[i]` 取 `not_started`/`completed`/`failed` 三态，`started_indexes` 记录「worker 真的开始过」，取消后据此把 `not_started` 提升为 `running`（264-268）。
- 获取点与跨度（列全）：222-223（`started_indexes.add`）、231-234（写回结果与耗时）、254-260（force 取消时构造 `confirmed` 并复制 `statuses`）。
- 锁内 I/O 或阻塞：无。`wait(pending, timeout=0.05, FIRST_COMPLETED)`（242-246）、`future.cancel()`（253）、`handler(**kwargs)`（227）、`executor.shutdown(wait=not force_cancelled, cancel_futures=force_cancelled)`（275）全部在锁外；全函数**没有** `future.result()` 调用（observed）。
- 异常与取消路径：`with lock` 保障；`ToolBatchCancelled` 在 269 抛出前 `finally`（274-275）必执行 `shutdown`；`submit_one`（215-234）内 handler 异常被 228-229 收进 `result`，231-234 的锁内写入仍会执行。
- 嵌套获取：无（`bind_execution_controller` 226 与 `handler(**kwargs)` 227 都不在锁内）。
- 粒度评估：紧凑。唯一可议之处是 254-260 在锁内构造 n 个 `ToolExecution` 对象（256-258 的字典推导），属 O(n) 纯 CPU，且只在取消路径发生一次。
- 建议（proposed）：可把 `confirmed` 的构造移到锁外——锁内只做 `snapshot = list(statuses)` 加 `list(results)`/`list(durations)` 浅拷贝，锁外再拼 `ToolExecution`。等价性：`ToolExecution` 只读快照值，构造不依赖锁内可变状态；**风险**：已运行的 worker 仍可能在 231-234 写入，所以锁内必须是浅拷贝而不是只拿容器引用（否则丢锁保护）。收益有限，属可选项。

### `llmfetcher.fetch.streamQueue`

- 受保护状态 / 不变量：每请求一个 `Queue(maxsize=10)`（`fetcher_handlers/onnxruntime.py:385`；`fetcher_handlers/openvino.py:151`）+ 一个守护生产者线程（405-406；170-171）。协议不变量：最后入队的一定是 `_StreamSentinel`（386；152），异常借队列传递（401；166）。
- 获取点与跨度（列全）：生产侧 `items.put(..., block=True)` 于 onnxruntime 399（文本块）、401（异常）、403（`finally` 里的 sentinel）；openvino 159（`streamer`）、166（异常）、168（sentinel）。消费侧 `items.get()` 于 409 / 174。队列原语的临界区只覆盖单次 put/get，元素生成（393 的 `generate_next_token()`、164 的 `pipeline.generate`）不在任何锁内。
- 锁内 I/O 或阻塞：**有**，且是这条流水线唯一的阻塞点——队列满时 `put(block=True)` 等消费者取走；队列空时 `get()` 无 timeout 地等生产者。
- 异常与取消路径：`finally`（402-403 / 167-168）保证 sentinel 入队，异常本身也入队（401 / 166）并由消费侧 412-413 / 177-178 重新抛出。**未覆盖路径（inferred）**：若消费者提前放弃（生成器被关闭）而队列已满，生产者 `finally` 里的 `put(block=True)` 可能长期无人取走；生产线程是 daemon（405 / 170），因此只泄漏线程、不阻塞进程退出。
- 嵌套获取：无（队列不嵌套其它锁）。
- 粒度评估：有界背压是刻意设计（`maxsize=10`），不属「持锁做慢操作」。真正的粒度问题是**队列容量与消费方节奏耦合**，以及 `finally` 里的阻塞 put。
- 建议（proposed）：给异常/sentinel 的入队改成带 timeout 的阻塞 `put`（超时后放弃），或把容量放大一格专留 sentinel（对 sentinel 用 `put_nowait`）。等价性：消费侧仍能读到异常与 sentinel；风险：极满时可能丢掉一段文本块（若走「清空一格」方案），故更保守的做法是只改 `finally` 里那一次 put。openvino 的 166/168 用默认 `block=True`，与 onnxruntime 401/403 的显式 `block=True` 语义一致（observed）。

### `llmfetcher.codex.appServer`

- 定位：**状态锁** `_lock`（`fetcher_handlers/codex_app_server.py:68`，RLock）。注释 64-67 明确它只保护 `_socket`/`_thread_id`/`_next_id`/`_generation` 与响应累积字段，**绝不跨 socket I/O 持有**，所以控制线程调 `close()` 不会被慢 `recv` 阻塞。
- 受保护状态 / 不变量：`_socket`（56）、`_thread_id`（57）、`_next_id`（58，`_id()` 在 164-166 的锁内完成「读 + 自增」，保证 id 唯一）、`_generation`（63，见 59-62 注释），以及 `CodexAppServerResponse` 的 `events`/`text`/`saw_text_delta`/`completed`/`tool_calls`/`usage`（字段定义 33-38；写入点 `_consume` 338 与 `_apply_turn_message` 的 381-382、387、391-392）。不变量：发布 socket 与自增 generation 在**同一个**状态锁块（136-142）内完成。
- 获取点与跨度（列全，10 处，v4 重核）：112-115（`_connect` 查已连并记下 opening generation）、136-142（发布新 socket + 自增 generation，或判定已被 `close()` 抢先）、164-166（`_id`）、178-180（`_connected_socket` 取 socket + generation 快照）、256-258（`_ensure_thread` 查已有线程）、276-277（写 thread id）、303-304（`create_completion` 读 `_thread_id`）、331-333（`_consume` 终态判读）、337-346（`_consume` 折叠一条消息）、426-429（`close` 置空并接走 socket 引用、`_generation += 1`）。
- 锁内 I/O 或阻塞：**无**（observed）。最长块 337-346 内只调 `_apply_turn_message`（359-395）：`params.get`、字符串拼接、`_text_from_item`（245-252），纯 CPU。`socket.recv`（214）、`socket.send`（189）、`connect`（124-129）、`socket.close`（436）全在状态锁之外。
- 异常与取消路径：全部 `with` 保障。`close()`（420-438）先在 426-429 取状态锁把 `_socket`/`_thread_id` 置空并接走旧引用，再在 433 **锁外**调 `_release_turn_lease(None)`，最后 434-438 锁外 `socket.close()`（`except Exception: pass`）；`abort_active_request()`（440-448）转调 `close()` 并 `return True`（符合基类契约 `fetcher_handlers/base.py:185-203`）。
- 嵌套获取：10 个块内都不取 `_exchange_lock`、也不取 `_lease_condition`（observed）；反向（交换锁 → 状态锁）存在，见下一节。
- 粒度评估：**紧凑**。状态锁只覆盖字段读写与一次消息折叠；v1 的「全程持锁 + 锁内 `recv` + 锁内 `yield`」已消除（observed）。
- 残留风险（observed 结构 / inferred 后果）：`_connect` 的「先查 112-115、后写 136-142」在 `connect()` 期间释放了状态锁，靠 `opening` generation 比对（137）发现被 `close()` 抢先：此时 143-148 关掉新 socket 并抛 `CodexAppServerError`，不发布半成品连接。`_connected_socket`（178-185）取到的引用随后可能被 `close()` 关闭，之后 `_send`/`_recv` 的收发会抛异常并被 `_recv` 的 217-218 转成 `CodexAppServerError`（`recv` 在已关闭 socket 上的具体异常类型未实测，unresolved）。
- 建议（proposed）：保持现状。可选加固是把「socket 收发必须在交换锁内」变成可验证约束（在 `_send`/`_recv` 里断言交换锁已被本线程持有，或把二者改为只能经交换锁进入的内部组合），当前覆盖依靠 6 个调用点（`_send` 4 + `_recv` 2）的自觉（observed）。本次不改码。

### `llmfetcher.codex.exchange`

- 定位：**协议/交换锁** `_exchange_lock`（`fetcher_handlers/codex_app_server.py:72`，RLock）。注释 69-71：「一次 JSON-RPC id 交换（发一个请求、收到同 id 的响应）不得在共享 socket 上交错」，并在把流式 delta `yield` 给调用方之前释放。**注意分工（v4）**：turn 级互斥由 `llmfetcher.codex.turnLease` 承担，交换锁只保证「单次 send→recv 交换」原子；两者都需要，因为 `close()` 会在 433 摘掉 lease（见下）。
- 受保护状态 / 不变量：不是字段锁，而是「同一时刻只有一个线程在共享 socket 上完成一次 `send` → `recv` 到同 id 的交换」。协议依据是 `_request`（191-205）的「发一个 id，循环读到同 id」（195-199）。
- 获取点与跨度（列全，2 处）：299-309（`create_completion`：`_connect` 300、`_ensure_thread` 301、`_id` 302、读 `_thread_id` 303-304、`turn/start` 发送 309）、335-351（`_consume` 单次 `_recv` 336 + 折叠 337-346 + 非本 id 消息的应答 350/继续 351）。
- 锁内 I/O 或阻塞：**有，且是设计意图**：`connect(open_timeout, close_timeout)`（124-129，超时取 `backend.timeout`）、`socket.send`（189，经 194/209/240/309）、`socket.recv(timeout=self.backend.timeout)`（214；`except TypeError` 回落到无 timeout 的 `recv()` 216）都在交换锁内。`yield chunk`（353）在**两把锁之外**（交换块 335-351 结束于 351）——v1 的「yield 持锁」已消除（observed）。
- 覆盖范围（observed）：socket 收发只发生在 `_send`（187-189）/`_recv`（211-225）两个方法里，其调用点全部落在交换锁内——`_recv` 2 处（196 属 `_request`、336 在 `_consume` 交换块内）；`_send` 4 处（194、209 经 `_notify`、240 经 `_handle_server_request`、309），而 `_request`（150、272）与 `_notify`（157）的调用者也都在交换锁内。`_send`/`_recv` 自身不加锁，因此这是**约定式覆盖**（见风险表）。
- 异常与取消路径：`with` 保障释放；`_request` 的 200-205 与 339-340 的 `raise` 都会释放交换锁。`_consume` 是生成器，`with` 块在每次迭代内闭合，不会把锁留到生成器终结（observed）。`close()`（420-438）不需要交换锁，因此可在 `recv` 阻塞期间执行；随后 `recv` 因 socket 关闭或 generation 不匹配失败（183-184、217-218）。
- 嵌套获取：交换锁内取状态锁（303-304、337-346，以及经 `_connect`/`_ensure_thread`/`_id`/`_connected_socket`/`_send`/`_recv` 的 112/136/164/178/256/276），方向恒为 `codex.exchange → codex.appServer`；状态锁内不取交换锁（observed）。两把都是可重入 `RLock`。**不取 `_lease_condition`**：lease 在 297 取得（早于 299），释放发生在 311 / 357 / 433，三处都在交换锁块之外（observed）。
- 粒度评估：**含阻塞风险**，但不可再缩——一次交换必须跨 `send` 与 `recv` 到同 id 串行化。v4 的分工是：**交换锁按次取放**（335 在 `while True` 循环内），**turn 级独占由 lease 负责**。
- 建议（proposed）：**撤回 v3 的建议**。v3 曾写「保持现状，(a) 不要改成整轮持有」——那条建议正是本次串线缺陷的来源：只用每次 recv 取放，第二个并发 turn 会在两次 recv 之间插进自己的 `turn/start`，且 `turn/completed`/usage 这类**无 id 的 notification** 会被折叠进当时正在消费的 response。v4 已用 active-turn lease 修掉（见下一节）。现行建议：(a) 保持「交换锁按次 + lease 按 turn」的分工；(b) 若将来去掉 lease，必须把交换锁改成整轮持有，两者不能同时缺。

### `llmfetcher.codex.turnLease`

- 定位：**active-turn lease**（`fetcher_handlers/codex_app_server.py:78-79`，v4 新增）。注释 73-77：一个 turn 从 `turn/start` 起拥有共享 socket，直到该 turn 结束；lease 是裸 token，条件锁只保护 token，**绝不跨 `recv` 或 `yield` 持有**，因此流式期间没有任何锁被持有。
- 受保护状态 / 不变量：`_lease_owner`（79）——`None` 或一个 `object()` token。不变量：(a) 至多一个 turn 持有 lease（86-89 的 `while self._lease_owner is not None: wait()`）；(b) 释放必须持有自己的 token（103-104 的 `self._lease_owner is not token` 直接返回）→ 迟到的旧 turn 不会清掉新 turn；(c) `token is None` 是 `close()` 的专用旁路（96-98 注释、433），会清掉任何持有者。
- 获取点与跨度（列全）：`_acquire_turn_lease`（83-90）的 86-89（`with self._lease_condition:` 内只有 `while` + `wait()` 与赋值 89）；`_release_turn_lease`（92-106）的 100-106（清空 105 + `notify_all` 106）。调用点：`create_completion` 297（获取）、311（握手/发送异常时释放）、`_consume` 的 `finally` 357、`close()` 433（token=None）。
- 锁内 I/O 或阻塞：条件锁块内**无 I/O**；`wait()`（88）会释放底层锁再阻塞（标准库语义），所以等待期间不持任何锁。`weakref.finalize(response, self._release_turn_lease, lease)`（316）在 GC 线程里取条件锁释放（inferred 时机）。
- 异常与取消路径：`create_completion` 在 297 取 lease 后 `try:`（298）包住 299-309 的交换块，`except BaseException:`（310）释放（311）再抛 → 握手失败不会漏掉 lease。`_consume` 的 `try/finally`（329/354）保证生成器被关闭、抛错或正常结束时都释放（357）。`close()` 在 433 无条件清空，保证 abort 后等待者不被一个注定失败的 turn 堵住。
- 嵌套获取：**无**（observed）。两个条件锁块（86-89、100-106）内只有 token 读写与 `wait`/`notify_all`；四个调用点（297、311、357、433）都不在交换锁块或状态锁块内——尤其 353 的 `yield` 与 357 的 `finally` 都在 335-351 的交换锁块之外。
- 粒度评估：**紧凑且正确地不用互斥锁**——它表达的是「turn 所有权」而不是「字段保护」，因此可以在整个流式响应期间「持有」而不阻塞 `close()`。
- 建议（proposed）：保持现状。(a) 不要把 lease 换成互斥锁：那会让 `close()` 无法在 `recv` 阻塞期间执行（注释 64-67 的约束）；(b) 若将来允许多 turn 并发（每 turn 一条 socket），需要把 `_lease_owner` 改成集合，并重新评估 `_generation` 的语义（当前 generation 是**每 handler** 的，不是每 turn 的）。

### `llmfetcher.graphMemory.store`

- 受保护状态 / 不变量：`nodes`（`graph_memory/graph_store.py:117`）、`_edges`（120，键 `(edge.key, relation)` 保留多关系）、`communities`（121）、`next_id`（122）。不变量：`_edges` 的键与 `RelationEdge.key`/`relation` 一致（275）；`delete_*` 后 `communities.clear()`（340、354）表示社区摘要不得与已删边混用。
- 获取点与跨度（列全；v3 整体 +1，v4 未变）：148-180（`upsert_entity`，含 151 调 `_find_same_as`）、252-276（`upsert_relation`）、317-320（`invalidate_relation`）、331-340（`delete_relation`）、345-355（`delete_entity`）、498-502（`clear`）。
- 锁内 I/O 或阻塞：无文件/网络/等待。锁内有 CPU 重活：`_find_same_as`（182-197）对每个节点及其别名调 `normalize_entity_id`（33-52，含 `re.sub` 与 `unicodedata.normalize`）；`delete_relation` 332 与 `delete_entity` 350 在锁内 `list(self._edges.items())` 全表拷贝（O(E) 内存）（observed）。
- 异常与取消路径：全部 `with` 保障（`_lock` 是 RLock，`graph_memory/graph_store.py:123`）。注意 `upsert_relation` 的端点检查 247 在**锁外**、写入在锁内（252-276）→ 与并发 `delete_entity` 组合可产生指向已删节点的边（observed 结构 / inferred 后果）。
- 嵌套获取：无（块内调用的 `_find_same_as`、`_iter_edges_between`（278-281）都不取锁）。
- 变更（observed）：v2 引入关键字参数 `lock`（当时标注为 `threading.RLock` 或 `None`），v3 把标注改为 `PooledLock` 或 `None`（`graph_memory/graph_store.py:521`，文档 524-529），并透传给 `replace_checkpoint(temp_path, target, lock=lock)`（550）。调用方 `graph_memory/handler.py` 在 570 取 `checkpoint_lock(target)`、571-572 持该句柄进入 `_save_locked`，经 582 `self.store.save(graph_path, lock=lock)` 传入。**v4 更正**：`lock` 参数现在是惰性的（`context_handlers/base.py:125-134` 不再引用它），退避**重新在检查点锁内** sleep（`context_handlers/base.py:89-90`，≤0.75 s）——v3 写的「重命名退避等待不再在检查点锁内 sleep」已作废；`PooledLock` 的 `_is_owned`/`_release_save`/`_acquire_restore` 代理（`lock_pool.py:294-337`）保留但无生产调用者。机制见 [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md) 的 `llmfetcher.context.checkpoint` 节。`save` 自身仍不取 `_lock`（observed）。
- 粒度评估：紧凑到中等。真正的问题不是临界区大小，而是**覆盖不全**：`get_entity`（199-200）、`edges`（283-284）、`edges_for`（286-291）、`neighbors`（293-312）以及序列化路径 `to_state`（481-490）、`save`（521-560，含临时文件、`os.fsync` 549、`replace_checkpoint` 550）、`from_state`（504-513）都不取 `_lock`（observed）→ 形成「加锁写 + 未加锁读」的可见性与迭代安全缺口（后果 inferred）。
- 建议（proposed）：(1) 把只读入口（199-200、283-291、293-312、481-490）纳入同一把 RLock，等价性：RLock 可重入且这些方法不阻塞；风险：`save()`（521-560）若整体加锁会把磁盘写关进临界区——所以推荐**只让 `to_state`（481-490）取锁**，让 535 的 `json.dumps` 与 537-550 的文件 I/O 留在锁外。(2) `upsert_relation` 把 247 的端点检查搬进 252 的锁内消除 TOCTOU，等价性：判断逻辑不变；风险：无。(3) `_find_same_as` 若成热点，可在锁内只复制 `(id, name, aliases)` 快照、锁外做归一化，等价性：`normalize_entity_id` 是纯函数；风险：快照期间新增节点不会被匹配到，语义由强一致变最终一致。

### `llmfetcher.rag.manifest`

- 受保护状态 / 不变量：`self.meta`（`rag_module/knowledge/manifest_store.py:34`，`ManifestMeta`）。不变量：落盘的 `entry_count`/`chunk_count`/`backend_ready`/`last_error` 与写入时刻的 `self.meta` 一致（注释 111-112）。
- 获取点与跨度（列全）：仅 113-141 一处（`save`），块内含 114-119（`self.meta` 赋值）、123-126（payload 拼装）、131（`mkdir`）、132（`mkstemp`）、134-137（`os.fdopen` + `json.dump` + `flush` + `fsync`）、138（`os.replace`）、140-141（`finally` 清理残留临时文件）。
- 锁内 I/O 或阻塞：**有**——建目录、临时文件、序列化、fsync、原子替换、失败清理全在锁内。
- 异常与取消路径：`with` 保障释放；`try/finally`（133-141）保证临时文件清理后异常继续上抛；`os.replace` 成功后 140 的 `os.path.exists(temporary)` 为假，不会误删目标。
- 嵌套获取：无。`load`（37-91）在 64-73 **不加锁**地改写 `self.meta`（observed 覆盖缺口）。
- 粒度评估：**偏大 / 含阻塞风险**。锁真正需要保护的只有 `self.meta` 的赋值与读取一致性，磁盘写不属于该不变量。
- 建议（proposed）：把锁收窄到 113-119（赋值 `self.meta` 并取一份局部 `payload_meta = self.meta`），123-141 的拼装与落盘移到锁外，另配一把只串行化写盘的锁（或依赖 `os.replace` 原子性）。等价性：`ManifestMeta` 在 157-165 构造后不再变更，payload 用的是同一份元数据，落盘内容不变。风险：(a) 两次并发 `save` 的落盘顺序可能与 `self.meta` 赋值顺序相反 → 磁盘上最后留下较早的那份 meta（当前实现隐式保证同序）；(b) `load`（64-73）仍是无锁写，建议一并纳入同一把锁。

### `llmfetcher.tlb.metrics`

- 受保护状态 / 不变量：类级共享 `_METRICS`（`rag_module_tlb/core.py:238`，键 `hits`/`misses`/`invalidations`/`errors`/`cache_loaded`）。实例范围是**进程单例级别**（类属性），跨所有 `TLBRAGHandler` 实例共享（observed）。
- 获取点与跨度（列全）：420-421（`_load_cache` 的 `cache_loaded = loaded`）、456-457（`hits += 1`）、476-477（`misses += 1`）、554-555（`_run_worker` 里 `worker.run` 异常的 `errors += 1`）、662-663、669-670、680-681、687-688、698-699、705-706（`_validate_cache_entry` 的五条失效路径 `invalidations += 1`）。每块只有 1 条语句。
- 锁内 I/O 或阻塞：无。
- 异常与取消路径：`with` 保障；单语句块不存在「持锁抛出」的中间态。
- 嵌套获取：`_METRICS_LOCK` 内不取别的锁（叶子）。它会在持有 `llmfetcher.tlb.agent` 配额时被取得（554，见该节），方向单一。原语为非可重入 `Lock`（237），若将来在这 10 个块内再取同一把锁会自锁（observed 原语 / unresolved 未来风险）。
- 粒度评估：紧凑，无需调整；`_METRICS["hits"] += 1` 是读-改-写，锁是必要的（dict 自增非原子）。
- 建议（proposed）：保持现状。可选把五处重复的「删条目 + 失效计数」收进一个小函数，等价性：同一把锁、同一计数；风险：无（纯重构）。

### `llmfetcher.tlb.tlb`

- 受保护状态 / 不变量：`self.tlb`（`rag_module_tlb/core.py:256`）字典，键为归一化查询键（`normalize_query_key` 199-214；`retrieve` 在 446 计算）。
- 获取点与跨度（列全）：318-319（写入新条目）、331-333（`invalidate_cache_entry` 判存+删）、343-345（`clear_cache`）、357-374（`save_cache` 里拼 `data` 快照）、449-450（`retrieve` 查表）、503-504（写回 `cache_candidate`）、660-661、667-668、678-679、685-686、696-697、703-704（`_validate_cache_entry` 的五条失效删除路径）。
- 锁内 I/O 或阻塞：无。文件与哈希都在锁外：`put_cache_entry` 的 `resolve_inside_root`（297）与 `_compute_file_attrs`（305）；`save_cache` 的临时文件写入与替换（377-384）；`_validate_cache_entry` 的 `resolve_inside_root`（658）、`is_file`（666）、`stat`（674）、`read_bytes` + `sha256`（694）。`_load_cache`（394-423）在 415 无锁写 `self.tlb[k]`，唯一调用点是 `__init__`（264），构造期无线程共享（observed）。
- 异常与取消路径：`with` 保障；`save_cache` 的写盘段（380-390）在锁外，失败先清理临时文件（386-389）再 `raise`，但被外层 `except OSError: pass`（391-392）吞掉（observed，磁盘错误被静默）。
- 嵌套获取：无。`retrieve` 内是**顺序**：449-450 取放 → 476-477 取 `_METRICS_LOCK` → 480 取配额 → 503-504 取放（observed）。`_validate_cache_entry` 内 5 组「取 `_tlb_lock` 删除 → 释放 → 取 `_METRICS_LOCK` 计数」同样是顺序（observed）。`_load_cache`（264 → 414 → `_validate_cache_entry`）在构造期取上述两把锁，无并发。
- 粒度评估：紧凑。`save_cache` 的 357-374 在锁内做 O(n) 快照（纯 CPU，可接受）。v1 记录的「固定临时名 `…tmp` 且 480 的调用点未被 `_tlb_lock` 串行化 → 两线程争同一临时文件」已消除（observed）：临时名现为 `f"{self.cache_path.name}.{uuid.uuid4().hex}.tmp"`（377-379，注释 375-376），`replace`（384）仍原子；505 的 `save_cache()` 调用点在配额块之外。
- 建议（proposed）：(a) 保持现状；(b) 391-392 的 `except OSError: pass` 建议至少落到一个 `last_error` 类字段，避免磁盘错误静默（属可观测性，不是粒度）。

### `llmfetcher.tlb.agent`

- 受保护状态 / 不变量：**不保护任何共享字段**。本轮把 v1 的 `threading.Lock`（`_agent_lock`）替换为 `threading.BoundedSemaphore(max(1, int(max_concurrent_workers)))`（`rag_module_tlb/core.py:261-263`），默认 `DEFAULT_WORKER_CONCURRENCY = 1`（235），构造参数 `max_concurrent_workers`（247）。注释 258-260 直接说明理由：每次检索新建 worker Agent、不读任何共享 handler 字段，因此它是**并发配额**而不是保护状态的互斥锁——v1 记录的「锁与 412-413 注释相矛盾」已由源码注释消解（observed）。
- 获取点与跨度（列全）：仅 480-481 一处（`with self._agent_slots:` 包住 `self._run_worker(query, query_key, known_start_node)`）。块内 1 条语句，真实临界区 = `_run_worker`（513-581）。
- 锁内 I/O 或阻塞：**有**。`_run_worker` 内：`create_read_file_tool`（532）、构造 `Agent`（542-548）、`worker.add_tool(read_tool)`（549）、**`worker.run(message)`（552）**（模型调用 + 工具调用 + 经 read_file 工具读索引文件）、`worker.clear_context()`（562）、`_extract_json` + `json.loads`（568-569）、`_validate_tlb_result`（576）、`_apply_trace_corrections`（579）。
- 嵌套获取（observed）：`tlb.agent → tlb.metrics`，路径 480 → 481 → 554（`worker.run` 的异常分支）。另有经 worker 内部的嵌套（同一线程、配额被占用期间）：worker `Agent.run` 取自己的 `llmfetcher.agent.termination`（`agent/core.py:1218,1807`）与工具批处理的 `llmfetcher.tools.executor` 局部锁（`tool_executor.py:195`）；worker 构造未传 `context_path`（`rag_module_tlb/core.py:542-548`；`Agent.__init__` 默认 `""` → `context_path = None`，`agent/core.py:73,144`），故 `_save_context`（`agent/core.py:910-911`）直接返回，**不会**在配额内取 `llmfetcher.context.checkpoint`（observed，条件：worker 不设 context_path）。worker 的模型调用若走后端流式实现，还可能触达 `llmfetcher.fetch.streamQueue`（条件性，未逐后端核对，unresolved）。
- 反向路径：静态未见「持 `_METRICS_LOCK`/`_tlb_lock` 再取 `_agent_slots`」的路径（`_METRICS_LOCK` 的 10 个块都是单语句，observed）→ 抽象家族图上无环。这是静态结论，不是无死锁证明。
- 自死锁风险（inferred）：配额默认 1，若同一线程在 `_run_worker` 期间重入 `retrieve`（例如 worker 工具回调回到 handler），会在 480 上永久阻塞；`BoundedSemaphore` 还在过度 `release` 时抛 `ValueError`（`with` 保证配对）。全 worktree 扫描未见任何调用点传入 `max_concurrent_workers`（observed）→ 运行时上限实际恒为 1，与 v1 的串行行为等价。
- 粒度评估：**含阻塞风险（整轮模型调用）**，但原语已改为正确表达「不保护状态、只限并发」的信号量；剩余问题属策略（一次完整检索占一个配额是否合适），不再是粒度问题。
- 建议（proposed）：保持现状。若将来提高并发上限，需先确认 `_run_worker` 不依赖「全局唯一 worker」的隐含假设（本轮检查：552 之前只读 `self.root`/`self.index_file_name`/`self.llm_fetcher`，其余为局部量，observed）；`tlb.agent → tlb.metrics` 的嵌套在多配额下仍安全（`_METRICS_LOCK` 块为单语句且无反向路径）。

## 本层锁之间的边（归属本文件）

| From | Relation | To | 模式 / 实例约束 | 条件与持锁区间 | 源码 | 等级 |
|---|---|---|---|---|---|---|
| `llmfetcher.codex.exchange` | acquire-while-held | `llmfetcher.codex.appServer` | 同客户端、同线程；两把都是 RLock | 交换锁内取状态锁：303-304（读 `_thread_id`）、337-346（折叠一条消息）、112/136（`_connect`）、164（`_id`）、178（`_connected_socket`）、256/276（`_ensure_thread`）、350 → 240 → 189 → 178 | `fetcher_handlers/codex_app_server.py:299-309,335-351` | observed |
| `llmfetcher.codex.appServer` | acquire-while-held | `llmfetcher.codex.exchange` | — | **未见**：10 个状态锁块（112-429）内无 `_exchange_lock`、无 `_lease_condition` | `fetcher_handlers/codex_app_server.py:112-429` | observed（未发现） |
| `llmfetcher.tlb.agent` | acquire-while-held | `llmfetcher.tlb.metrics` | 同检索器、同线程；配额 → 非可重入 Lock | 配额持有期间 `_run_worker` 的 `worker.run` 异常分支取 `_METRICS_LOCK` | `rag_module_tlb/core.py:480-481,551-559` | observed |
| `llmfetcher.tlb.agent` | acquire-while-held | `llmfetcher.agent.termination` | worker 自己的 Agent 实例 | 配额持有期间 `worker.run(message)`（552）内部取该 Agent 的 `_termination_lock` | `rag_module_tlb/core.py:552`；`agent/core.py:1218,1807` | observed（结构） |
| `llmfetcher.tlb.agent` | acquire-while-held | `llmfetcher.tools.executor` | worker 的 `ToolExecutor` 局部锁 | 条件：worker 在 552 的 `run` 里发起工具批处理（是否发生取决于模型输出，未测运行时频率） | `rag_module_tlb/core.py:549,552`；`tool_executor.py:195,222` | observed（结构）/ unresolved（频率） |
| `llmfetcher.context.checkpoint` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池（`context_handlers.checkpoint_locks`）、同线程；守卫是 RLock | `release()` 后 `_unpin` 取守卫（`lock_pool.py:355-357`）；同键重入或跨句柄时 `_pin`/`_resolve`（241、292、308）也在仍持有该键互斥锁时取守卫 | `lock_pool.py:153-205,347-357`；`context_handlers/base.py:67` | observed |
| `llmfetcher.context.retrievedIndex` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池（`context_handlers.index_locks`）、同线程；守卫是 RLock | 机制同上；同一 key 的嵌套 `with` 会走 `_pin` | `lock_pool.py:153-205,347-357`；`context_handlers/retrieved.py:76` | observed |
| `llmfetcher.swarm.graph.save` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池（`execution_graph.save_locks`）、同线程；守卫是 RLock | 机制同上 | `lock_pool.py:153-205,347-357`；`swarm_module/execution_graph/graph.py:138` | observed |
| `llmfetcher.lockPool.guard` | （未发现）acquire-while-held | 任意池化互斥锁 | — | `_guard` 块（132-205）内无 `entry.lock.acquire()`/`release()` | `lock_pool.py:132-205` | observed（未发现） |
| `llmfetcher.codex.turnLease` | acquire-while-held | `llmfetcher.codex.exchange` / `llmfetcher.codex.appServer` | — | **未见**：条件锁块 86-89 / 100-106 内不取任何别的锁；lease 的取得（297）在交换锁（299）之前 | `fetcher_handlers/codex_app_server.py:86-89,100-106,297-299` | observed（未发现） |

## 跨模块边界（X-01：llmfetcher 的检查点锁 ↔ angelus 的 `context_locks`）

- 权威记录：本条是 llmfetcher 侧的边界说明；angelus 侧把 `context_version_module.context_locks` 记在根文档 [../LOCK_RELATION.md](../LOCK_RELATION.md)（其「锁家族」表与 `angelus.store.contextVersion` 一节）。两侧文档各自只声明本侧事实，跨侧结论以两处合读为准。
- 两把**不同**的互斥锁，同一个路径键（observed）：llmfetcher 侧 `llmfetcher.context.checkpoint` 的池是 `_CHECKPOINT_LOCKS = LockPool("context_handlers.checkpoint_locks")`（`context_handlers/base.py:31`），键是 `str(Path(path).resolve())`（`context_handlers/base.py:49`）；angelus 侧 `_CONTEXT_LOCKS = LockPool("context_version_module.context_locks")`（`angelus/modules/context_version_module/store.py:649`），键是 `path.resolve()`——**`Path` 对象而不是 `str`**（同文件 668）。两者池实例不同、键类型不同（即使共池也不会命中同一条目），因此**不能**把二者当成同一把锁。
- 跨二者的唯一串行手段（observed，边界契约）：SQLite 的 `BEGIN IMMEDIATE`（跨进程/跨连接，`context_handlers/durable.py:254`、`context_handlers/storage.py:496,602`）+ 乐观版本 CAS（`head.revision != expected_revision` → `ContextConflictError`，`context_handlers/durable.py:343-344`；成功后 `revision+1`，373）。进程内两把锁互不可见，因此任何「先读 head、再判、再写」的序列都必须落在这两样东西之内，而不是靠对侧那把锁。
- 单向边，无环（observed）：llmfetcher **不 import angelus**（`lock_pool.py:39-41` 声明同一契约各持一份实现；全 llmfetcher 扫描无 `import angelus`），所以跨模块调用只可能是 angelus → llmfetcher，反向不存在 → 抽象图上没有「llmfetcher 锁 → angelus 锁」的边，不可能经 llmfetcher 侧闭环。
- 观察到的嵌套方向（observed，angelus 侧持锁进入 llmfetcher）：`angelus/modules/context_version_module/store.py:539`（`with self._lock:`，即 angelus 的 `context_locks`）→ 542 `_activate` → 600 `linear.activate_edit(...)`（llmfetcher `context_handlers/linear/handler.py:1332-1344`）→ 1342 `_save_durable` → 1300 `store.save_context` → `context_handlers/durable.py:253` 取 `checkpoint_lock(<数据库>)`。顺序恒为「angelus 控制锁 → llmfetcher 检查点锁（数据库键）」。
- 两处已观察到的**绕过**（observed 结构 / inferred 后果，均为 angelus 侧行为，权威记录在 angelus 文档）：(a) 指针文件的 `os.replace`（`context_handlers/linear/handler.py:1323`）在 `activate_edit` 路径上既不持 llmfetcher 指针锁也不持数据库锁（llmfetcher 侧已登记，见 [context_handlers/LOCK_RELATION.md](context_handlers/LOCK_RELATION.md) 的「例外」条目）；(b) legacy 分支（`angelus/modules/context_version_module/store.py:606-633`）直接 `sqlite3.connect` 对同一 `<pointer>.sqlite3` 做 `DELETE`/`INSERT`/`commit`，**完全不经过** llmfetcher 的 `checkpoint_lock`，只靠 SQLite 自身锁与 `busy_timeout=30000`（607）。这属于外部参与者绕过本模块锁契约，llmfetcher 侧无法在自身代码里消除；建议在 angelus 侧改为调用 `linear.save(...)` 或 `activate_edit(...)`。
- 证据限制：本条只静态核对了 angelus 侧 `store.py` 的锁与写入路径（539、600、606-633、642、649、668）与 llmfetcher 侧的键/池定义；未运行任何跨模块并发测试，也未比对两份 `lock_pool.py` 实现（unresolved，见风险表末行）。

## 行号复核（本轮未改动、或仅行号整体平移的条目）

| 条目 | 结论 | 依据（当前源码） |
|---|---|---|
| `llmfetcher.agent.termination` | 行号与结论均未变 | `agent/core.py:209-212`（两 Event + 非可重入 Lock）、282-283、1218-1219、1807-1808；`set()` 269、`clear()` 1216-1217、`is_set()` 1793/1806 |
| `llmfetcher.execution.control` | 行号与结论均未变 | `execution/control.py:58-63`、块 68-69 / 94-105 / 137-140 / 150-151；`wait_for_stop` 的 `wait` 在 164、`put` 193、`get_nowait` 204 都在锁外 |
| `llmfetcher.tools.executor` | 行号与结论均未变 | `tool_executor.py:195`（局部 Lock）、202（池）、块 222-223 / 231-234 / 254-260、`wait` 242-246、`shutdown` 275、无 `future.result()` |
| `llmfetcher.fetch.streamQueue` | 行号与结论均未变 | `fetcher_handlers/onnxruntime.py:385,399,401,403,405,409`；`fetcher_handlers/openvino.py:151,159,166,168,170,174` |
| `llmfetcher.graphMemory.store` | 行号与结论均未变（v4 该文件未改动；v3 的 +1 已计入） | `graph_memory/graph_store.py:123`（RLock）、块 148-180 / 252-276 / 317-320 / 331-340 / 345-355 / 498-502；`save` 仍为 521-560（`os.fsync` 549、`replace_checkpoint` 550），`lock` 参数标注为 `PooledLock` 或 `None` |
| `llmfetcher.rag.manifest` | 行号与结论均未变 | `rag_module/knowledge/manifest_store.py:35`（RLock）、块 113-141、`mkdir` 131、`mkstemp` 132、`fsync` 137、`os.replace` 138、`unlink` 141 |
| `swarm_module/`（全部条目） | v4 无代码改动，锁家族、46 处拓扑锁块与 21 个 `self._emit(` 调用点的结构结论均未变；仅 `lock_pool.py` 引用按 +6 更新 | `graph.py:232,236,240,1859,1988,2042`，`task_bus.py:124`；逐条见 [swarm_module/LOCK_RELATION.md](swarm_module/LOCK_RELATION.md) |
