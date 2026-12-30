# swarm_module/LOCK_RELATION.md

- 父文档：[../LOCK_RELATION.md](../LOCK_RELATION.md)
- 范围：`llmfetcher/swarm_module/`；状态 **updated**（v4 同步，静态阅读 + 逐条行号复核；未运行代码、未采样线程）。
- 本轮核对修订（v4）：工作树 HEAD `5c760dc`（本轮三个提交 `a1ca267`、`a1df811`、`5c760dc`）。**`swarm_module/` 本轮无代码改动**：`execution_graph/graph.py`、`task_bus.py` 与 v3 逐条一致，本文件 46 处 `with self._topology_lock:`（288…2256）、21 个 `self._emit(` 调用点（含 1402）、`graph.py:119,122-138,232,236,240,361-365,600,1782,1859,1988,2021-2025,2042`、`task_bus.py:124` 已重新逐条核对，结论与行号均未变（observed）。唯一变化来自 `llmfetcher/lock_pool.py`：`5c760dc` 引入私有哨兵 `_MISSING`（79-82），该文件 **≥79 的行号整体 +6**，本文件所有 `lock_pool.py` 引用已按 +6 更新（`_prune` 现 190-205，`if victim is _MISSING` 202-203）；哨兵改动不改变 pin / 淘汰 / 超限语义（`lock_pool.py:190-205`）。`graph_memory/graph_store.py:549`（fsync）仍有效（该文件本轮未改动）。
- 测试（仅记录，不作为本文件的证据来源）：协调者报告子模块 `cd llmfetcher && pytest tests` → 164 passed；本轮（v4）未复跑任何测试，也未据此推断无死锁。
- 不纳入：`llmfetcher/tests/`。

## 清单

| Lock ID | 定义 | 原语 | 实例范围 / 键 | 生命周期 | 证据 |
|---|---|---|---|---|---|
| `llmfetcher.swarm.graph.topology` | `execution_graph/graph.py:232` | RLock | 每 ExecutionGraph | 图生命周期 | observed |
| `llmfetcher.swarm.graph.hooks` | `execution_graph/graph.py:236` | Lock | 每 ExecutionGraph | 图生命周期 | observed |
| `llmfetcher.swarm.graph.save` | `execution_graph/graph.py:119`（`_SAVE_LOCKS` = `LockPool("execution_graph.save_locks")`）+ `_save_lock(destination)`（122-138） | **`PooledLock` 句柄**，底层每键一把 `RLock`（`lock_pool.py:91`）；v2 的 `_SAVE_LOCKS_GUARD` 已删除 | 按目标文件 `Path.resolve()`（138） | 进程生命周期；**空闲条目按 LRU 淘汰**（上限默认 256，`lock_pool.py:52`；环境变量 `LLMFETCHER_LOCK_POOL_LIMIT`，`lock_pool.py:55`），持有或等待中（`pins > 0`）的条目不淘汰 | observed |
| `llmfetcher.swarm.graph.shutdown` | `execution_graph/graph.py:240` | Event | 每 ExecutionGraph | 图生命周期；`shutdown()` 置位（600），运行前 clear（1782） | observed |
| `llmfetcher.swarm.graph.executor` | `execution_graph/graph.py:1859,1988,2042` | `ThreadPoolExecutor` + `Future` | 每 `run()` 一次 | 单次运行 | observed |
| `llmfetcher.swarm.taskBus` | `task_bus.py:124` | `threading.Condition`（自带一把 RLock） | 每 TaskBus（每图一个） | 图生命周期 | observed |

### `llmfetcher.swarm.graph.topology`
- 保护：`agent_dict`、依赖边、mapper/router、任务分配与调度位（`_scheduler_active`、`_user_turns` 等）。
- 获取点（46 处 `with self._topology_lock:`，已按 +5 复核）：288、492、510、537、573、601、681、715、748、787、815、867、967、999、1017、1066、1126、1138、1201、1363、1383、1415、1445、1467、1484、1560、1618、1638、1652、1669、1700、1711、1773、1786、1872、1895、1936、1958、2010、2086、2122、2134、2150、2159、2166、2256。
- 关键约束（源码注释 594-595）：**模型/工具调用期间不持有拓扑锁**；`shutdown()` 在锁外先置位 `_shutdown_requested`（600）再进锁清理（601）。
- **除 `graph.py:1402` 外**，其余 20 个 `self._emit(` 调用点均在拓扑锁外（observed，缩进核对）：全文 21 个 `self._emit(` 调用点逐条按缩进比对，只有 1402（`dynamic_remove_agent`）落在 `with self._topology_lock:`（1383，缩进 8）块内（缩进 12）。此条沿用上轮更正后的结论（它与源码注释 234-235 的表述一致），行号本轮整体 +5；逐条新行号见下文粒度小节第 2 条。

### `llmfetcher.swarm.graph.hooks`
- 保护 `self.hooks` 列表：`add_hook`（469）、`remove_hook`（482）、`_emit` 复制元组（626）。
- `_emit`（605-634）：先 `_record_node_state`（618），再在锁内取 `hooks` 元组（626-627）并**立即释放**，然后逐个同步调用（628-630）；`TracePersistenceError` 重新抛出（633），其它异常吞掉（634）。
- 因此「钩子体」通常在**不持图锁**的情况下进入 angelus 的锁（见根文档跨子域表）；**唯一已观察到的例外**是 `graph.py:1402`——调用方已在 `with self._topology_lock:` 内调 `_emit`，该路径下钩子体是持拓扑锁进入的（observed，见下文粒度小节第 2 条）。

### `llmfetcher.swarm.graph.save`
- `save()`（347-366；落盘段 359-366）在 `with _save_lock(destination):`（361-365）内写临时文件（363-364）再替换（365，`Path.replace` 原子替换）→ 持锁做文件 I/O。`to_snapshot` 在 360、**在锁外**。
- 键为 `destination.resolve()`（138）；不同会话若保存到同一路径共享同一把互斥锁。
- 池化（v3）：`_SAVE_LOCKS`（119）= `LockPool("execution_graph.save_locks")`，注释 116-118 声明「空闲目标按 LRU 淘汰；持有或等待中的目标不淘汰，因此一个快照文件不会被两把不同的锁替换」；`_save_lock`（122-138）只做 `_SAVE_LOCKS.borrow(destination.resolve())`。锁身份是「(池, 键)」而非句柄对象：每次 `_save_lock` 调用得到**新** `PooledLock` 句柄（`lock_pool.py:140-151`），同一键的多个句柄共享池里同一条目；`__enter__` 先 pin 再等锁（`lock_pool.py:241-243`），`__exit__` 先释锁再 unpin（347-357）→ 持有或等待期间 `pins > 0`，`_prune` 只淘汰 `pins == 0` 的条目（190-205）（observed 代码结构 / inferred 互斥结论，未做运行期验证）。上限不是硬上界：全部条目都在用或等待时 `_prune` 直接返回（202-203）。

### `llmfetcher.swarm.graph.executor`
- `run()`（1679）内 `with ThreadPoolExecutor(...)`（1859-1861），`executor.submit`（1988），`future.result()`（2042）等待单个 Agent 完成。
- `_shutdown_requested` 在 `while` 条件（1862、1891）与 2017 检查。
- **已定性（observed，缩进核对，行号 +5）**：`future.result()`（2042，缩进 20）**不在** `with self._topology_lock:` 块内（相邻拓扑块为 2010-2013 与 2086-2093）→ 不存在「持拓扑锁等待 Agent 结束」的阻塞边。详见下文「临界区与锁粒度」中 `llmfetcher.swarm.graph.executor` 条目（未做运行期断言验证）。

### `llmfetcher.swarm.taskBus`
- `Condition()`（124）；`with self._condition:` 于 178、199、245、290、324、354、379、405、425、440、455；`notify_all()` 于 183、269、296、340；`wait(remaining)`（410）等待超时释放锁。
- 另有 `with bus._condition:`（546）访问同一条件变量（跨任务总线引用）。

## 本地边

| From | Relation | To | 条件 | 源码 | 等级 |
|---|---|---|---|---|---|
| `llmfetcher.swarm.graph.hooks` | （无嵌套）callback → 外力锁 | `angelus.*` | 钩子在释放 `_hooks_lock` 后同步执行 | `graph.py:626-634` | observed（根文档） |
| `llmfetcher.swarm.graph.executor` | wait-for | Agent 池线程 | `future.result()`（2042，缩进 20）在拓扑锁外；`wait(...)`（2021-2025）同样在锁外 | `graph.py:2042` | observed |
| `llmfetcher.swarm.graph.save` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池（`execution_graph.save_locks`）、同线程；守卫是 `RLock`（`lock_pool.py:116`）。`release()` 后 `_unpin` 取守卫（`lock_pool.py:355-357`）；同键重入时 `_pin`（241）也在仍持有该键互斥锁时取守卫。反向未见 → 跨边界权威记录在 [../LOCK_RELATION.md](../LOCK_RELATION.md) | `lock_pool.py:153-205,347-357`；`swarm_module/execution_graph/graph.py:138` | observed |
| `llmfetcher.swarm.taskBus` | condition-wait | 任务完成/超时 | `wait(remaining)` 释放锁后等待，`notify_all()` 唤醒 | `task_bus.py:410,183,269,296,340` | observed |
| `llmfetcher.swarm.graph.topology` | reentrant acquire | 自身 | 同函数内嵌套 `with self._topology_lock:`（多处） | `graph.py` 多处 | observed（RLock 可重入） |

## 风险 / 覆盖

- （已结清）`future.result()`（2042）不在拓扑锁内，故「持图锁等待任意 Agent 整轮」不成立（observed，静态缩进核对；建议后续以运行期断言护栏长期验证）。
- （沿用 observed）`self._emit("graph", agent_name, "dynamic:remove_agent", ...)`（`graph.py:1402`）位于 `with self._topology_lock:` 块内（1383-1403），见「临界区与锁粒度」与根文档跨子域表。
- 保存锁池（v3）：`_SAVE_LOCKS` 已改为有界池（`lock_pool.py:190-205` 淘汰 `pins == 0` 的 LRU 条目）→ v2 记录的「`_save_lock` 池无淘汰（按目标路径增长）」结论**作废**；仍成立的两条边界：(a) 上限默认 256（`lock_pool.py:52`，可用 `LLMFETCHER_LOCK_POOL_LIMIT` 覆盖，55；模块导入时读一次，113），(b) **上限不是硬上界**——全部条目都在用或等待时 `_prune` 直接返回（202-203）。条目数与真实淘汰频次未测。
- 池化副作用（observed）：`_save_lock` 每次返回新句柄，不能用句柄 `is` 比较锁身份；本文件范围内未见此类比较。若有人绕过句柄、直接对 `current_lock()`（`lock_pool.py:279-292`）返回的 `RLock` 加锁，该条目 `pins == 0` 可被淘汰 → 同一目标出现两把互斥锁（未见这种用法，unresolved 未来风险）。
- `_hooks_lock` 只在复制时短暂持有；钩子执行不在锁内（observed）。

## 临界区与锁粒度

- 本轮（v4 同步）对象：`swarm_module/` 无代码改动，只做行号与结论复核；唯一需要跟随更新的是 `llmfetcher/lock_pool.py`（`_MISSING` 哨兵，≥79 行 +6）。v3 的改动对象是 `execution_graph/graph.py`（仅 `_SAVE_LOCKS` 家族 + 行号整体 +5）与 `lock_pool.py`（池设施）。为判定拓扑锁的嵌套，外部边界证据仍取 angelus 侧 `agent_control.py`（未改动）。
- 方法：静态阅读 + 按缩进计算的 `with` 块范围（未运行代码、未采样线程、未做线程转储）。跨度写作「`with` 起始行-块末行」。
- **不作运行时结论**：不给出实例数、持锁时长或吞吐，也不声称无死锁。
- 「粒度评估」三档：紧凑 / 偏大（锁内含 CPU 重活或 O(n) 拷贝）/ 含阻塞风险（锁内有 I/O、等待、sleep 或 join）。

| Lock ID | 受保护状态 | 获取点 | 临界区跨度 | 锁内 I/O 或阻塞 | 粒度评估 | 证据 |
|---|---|---|---|---|---|---|
| `llmfetcher.swarm.graph.topology` | `agent_dict`、`_successors`/`_predecessors`、`_mappers`/`_routers`/`_router_scopes`、`_routing_nodes`、`_node_states`（`execution_graph/graph.py:218`）、`_identities`（219）、`_task_by_agent`/`_task_by_id`（216-217）、`_user_turns`（224）、`_scheduler_active`（226） | 46 处：288, 492, 510, 537, 573, 601, 681, 715, 748, 787, 815, 867, 967, 999, 1017, 1066, 1126, 1138, 1201, 1363, 1383, 1415, 1445, 1467, 1484, 1560, 1618, 1638, 1652, 1669, 1700, 1711, 1773, 1786, 1872, 1895, 1936, 1958, 2010, 2086, 2122, 2134, 2150, 2159, 2166, 2256 | 逐块跨度见下（最长 288-340 与 1201-1244） | **无**文件 I/O、网络、sleep、`Event.wait`、`Thread.join`、`future.result()`；但有 12 处嵌套取 `llmfetcher.swarm.taskBus` 条件锁、1 处（1402）锁内调 `_emit`、1 处（1913）锁内调用户 mapper | 中等（多数 1-20 行，少数 28-52 行） | observed |
| `llmfetcher.swarm.graph.hooks` | `self.hooks` 列表（`execution_graph/graph.py:237`） | 469, 482, 626 | 469-470, 482-487, 626-627 | 无 | 紧凑（复制元组后立即释放，钩子调用在锁外） | observed |
| `llmfetcher.swarm.graph.save` | 每目标路径的「临时文件 + 原子替换」序列化（池 `execution_graph/graph.py:119`，`_save_lock` 122-138） | 138（`borrow`，不取锁；池守卫 `lock_pool.py:154-165`）, 361 | `lock_pool.py` 154-165 / 168-176；`execution_graph/graph.py` 361-365 | **有**：`mkdir`（362）、`write_text(json.dumps(...))`（364）、`replace`（365）；**没有** `fsync` | **偏大**（写盘在锁内），可缩小 | observed |
| `llmfetcher.swarm.graph.shutdown` | `Event`（`execution_graph/graph.py:240`），无互斥临界区 | 600（`set`）；观察点 1862, 1891, 2017；复位 1782 | 无 `with` 块（单行原子调用） | 无（2021-2025 的 `wait(..., timeout=0.5)` 是 `concurrent.futures.wait`，且在所有锁之外） | 紧凑 | observed |
| `llmfetcher.swarm.graph.executor` | 线程池与 `Future` 表（1859 池；1988 `submit`；2042 `result`） | 1859, 1988, 2042 | 池上下文 `with ThreadPoolExecutor(...)`（1859-1861）覆盖到 2204（`run` 的 `return` 在 2205） | `wait(timeout=0.5, FIRST_COMPLETED)`（2021-2025）与 `future.result()`（2042）均在**所有锁之外**；退出池上下文时 `__exit__` 会 `shutdown(wait=True)`（inferred，标准库语义） | 不持互斥锁 | observed（位置）/ inferred（`__exit__` 语义） |
| `llmfetcher.swarm.taskBus` | `_assignments`（`task_bus.py:125`）、`_task_states`（126）、`_reports`（127）、`_inboxes`（128） | 178, 199, 245, 290, 324, 354, 379, 405, 425, 440, 455, 546 | 178-183, 199-206, 245-270, 290-297, 324-340, 354-356, 379-381, 405-411, 425-429, 440-441, 455-466, 546-554 | **有**：`self._condition.wait(remaining)`（410，`Condition.wait` 先释放底层锁再等、唤醒后重取）；`notify_all()`（183, 269, 296, 340）不阻塞 | 多数紧凑；`submit_report`（245-270）与 `to_snapshot`（455-466）中等 | observed |

### `llmfetcher.swarm.graph.topology`

- 受保护状态 / 不变量：拓扑与调度位（`execution_graph/graph.py:213-226`）、`_node_states`（218）、`_identities`（219）、`_task_by_agent`/`_task_by_id`（216-217）、`_user_turns`（224）、`_scheduler_active`（226）。注释 231 声明「拓扑变更短且与 Agent 执行无关」；594-595 声明「不跨模型或工具调用持锁」。
- 获取点与块跨度（列全，46 处，全部 +5）：288-340、492-495、510-518、537-556、573-574、601-603、681-693、715-716、748-763、787-800、815-831、867-876、967-969、999-1007、1017-1022、1066-1096、1126-1130、1138-1149、1201-1244、1363-1372、1383-1403、1415-1426、1445-1451、1467-1470、1484-1492、1560-1579、1618-1628、1638-1639、1652-1665、1669-1677、1700-1704、1711-1714、1773-1781、1786-1814、1872-1875、1895-1924、1936-1943、1958-1966、2010-2013、2086-2093、2122-2129、2134-2137、2150-2157、2159-2163、2166-2186、2256-2275。
- 最长三块：288-340（`snapshot()`，52 个 body 行）、1201-1244（`redispatch_task`，43 行；1159 定义，复活/重新分派路径）、1895-1924（提交前取调度快照，29 行）。另有 1560-1579 拼诊断文本。
- 锁内 I/O 或阻塞（定向回答「`_topology_lock` 各 `with` 块内是否有长操作」）：**46 个块内都没有**文件 I/O、`time.sleep`、`Event.wait`、`Thread.join`、`future.result()`、队列阻塞或 SQL（observed，静态逐块扫描）。块内确实存在、但不属 I/O 阻塞的成本：
  - 排序/遍历/字符串拼装：1561-1579（拼「Current agents / connections」诊断文本）、2166-2186（可达性遍历）、1913 `_build_input`（→ 2298-2341，按前驱输出体积做 `str()` 与 `join`，尺寸随输出长度增长）。
  - `time.time()`：691、1090、1240。
  - 对象构造：547-551、688-693、1086-1091。
- 锁内**跨锁与回调**（共四类）：
  1. 嵌套取任务总线锁（12 处）：337（`snapshot()` → `to_snapshot`）、538 与 545（`view_snapshot`）、1070（`create_assignment`）、1143/1146/1148（回滚任务）、1208/1213/1222（`redispatch_task`）、1792（`run()` 起始读 `task_states`）、2269（`_drain_dynamic_ready`）。方向固定为 `topology → taskBus`；`task_bus.py` 不引用图对象，静态未见反向（observed）。
  2. **锁内调 `_emit`**：`graph.py:1402`（`dynamic_remove_agent`）的 `self._emit("graph", agent_name, "dynamic:remove_agent", ...)` 落在 1383-1403 的 `with self._topology_lock:` 块内（缩进 12 > 8）。`_emit`（605-634）先调 `_record_node_state`（618），后者在 681-693 **再次取同一把 RLock**（同线程重入）；随后 626-627 取 `_hooks_lock` 并立刻释放，钩子在 628-630 同步调用。因此在 1402 这条路径上，钩子体是在**持有拓扑锁**时进入 angelus 的锁的（observed）。除 1402 外，其余 20 个 `self._emit(` 调用点（578, 723, 1098, 1151, 1246, 1303, 1374, 1428, 1452, 1471, 1493, 1630, 1784, 1852, 1857, 1972, 2043, 2055, 2107, 2199）都在锁外。
  3. 锁内调用户回调：`_reset_control_for_invocation`（1593-1598）在 1244 与 1625 被调用，它 `getattr(control, "reset_for_new_invocation")` 后同步调用；angelus 侧实现 `agent_control.py:278-289` 会取 `angelus.app.agentControl.session`（`SessionRunControl._lock`，`agent_control.py:284`），并在 288 再取 `angelus.app.agentControl.view`（`agent_control.py:123`）→ 形成 `llmfetcher.swarm.graph.topology → angelus.app.agentControl.session → angelus.app.agentControl.view` 的嵌套（observed；该外部文件的权威记录在 angelus 子树，本轮未改动）。反向（持 angelus 控制锁进图方法）只在该文件 18 个 `with self._lock:` 块内检查，未见调用图方法（observed，范围限该文件）。
  4. `_build_input`（1913，块 1895-1924 内）会调用户提供的 mapper（2325-2327）→ 锁内用户回调；mapper 若回调图方法，靠 RLock 同线程重入（observed 结构 / inferred 重入可用性）。
- 异常与取消路径：全部 `with` 保障（RLock，232）。块内有 `raise`/`return`/`continue` 提前退出（如 296、306、1486、2258），`with` 仍释放；2086-2093 位于 `except` 分支内，异常路径上锁仍成对（observed）。
- 粒度评估：整体**紧凑**（多数块 1-20 行、只做内存读写）；288-340、1201-1244、1895-1924、2166-2186 偏大但都是纯 CPU/内存；`snapshot()`（288-340）必须原子读多个索引才能得到一致快照，不宜拆。真正的风险不是长度，而是**嵌套**（上述 4 类）。
- 建议（proposed）：
  1. 1402 的 `_emit` 移出 1383-1403（锁内只算好消息与事件参数，出锁后再 emit）。等价性：`_emit` 只用不可变的名称/消息，且 1400 之后才调用，不依赖锁内后续可变状态；风险：删除与发事件之间出现窗口，监听者可能看到「已被删但还没收到 `dynamic:remove_agent`」的中间态；若需要严格顺序，则保留锁内调用但把 `topology → hooks` 登记进顺序约束。
  2. 12 处 `taskBus` 嵌套：只读类调用（337、538、545、1792、2269 的 `to_snapshot`/`task_states`/`get_assignment`）可移到锁外，等价性——总线有自身独立锁，只读结果不要求与拓扑同事务；**风险**：`redispatch_task`（1201-1244）与 `dispatch`（1066-1096）依赖「拓扑检查 + 任务注册」原子配对，若拆开，两线程可能为同一 agent 各建一个 assignment → 写入类调用保持现状。
  3. `_reset_control_for_invocation` 留在锁内是必要的（注释 1623-1624：fresh 局部状态必须在 turn 对调度器可见之前装好），但建议把该嵌套写入根文档跨子域表，并请 angelus 侧保证 `reset_for_new_invocation` 内不回调图方法（本轮未见）。
  4. `_build_input` 先把 `self._mappers.get(agent_name)`（2325）与 `_predecessors`（2313）在锁内取出、把 2319-2341 的实际拼装移到锁外。等价性：`outputs` 在调度线程内读写、mapper 的输入是已完成的输出快照；风险：出锁后 `self._mappers`/`self._predecessors` 可能被并发修改，故必须在锁内复制 `predecessors` 与 `mapper` 引用（本轮未验证运行时行为）。

### `llmfetcher.swarm.graph.hooks`

- 受保护状态 / 不变量：`self.hooks` 列表（`execution_graph/graph.py:237`）。不变量：`_emit`（605-634）先在 626-627 复制出元组，再在 628-630 同步调用，因此分发期间增删钩子不影响当前事件。
- 获取点与跨度（列全）：469-470（`add_hook` 追加）、482-487（`remove_hook`，含 `try/except ValueError: return False`）、626-627（`_emit` 复制元组）。
- 锁内 I/O 或阻塞：无，三个块都只有 1-2 条语句。
- 异常与取消路径：`with` 保障；482-487 的 `return False`（486）与 `return True`（487）在 `with` 内提前返回，锁正常释放。
- 嵌套获取：`_hooks_lock` 内不取其它锁。反向存在：`_emit` 被持拓扑锁的 1402 调用时顺序是 `topology → hooks`（observed）；`_record_node_state`（618 → 681-693）在取 `_hooks_lock` **之前**取拓扑锁，因此全仓观察到的顺序一致为 `topology → hooks`，未见 `hooks → topology`（observed）。
- 粒度评估：紧凑，本文件里最小的临界区之一。
- 建议（proposed）：保持现状。可选把 `hooks` 改成不可变元组 + 写时复制替换，读侧 626-627 连锁都不需要；等价性——分发语义不变；风险——`add_hook`/`remove_hook`（469-487）以外的直接引用会失效（本轮未发现外部直接访问 `hooks`，属 unresolved）。

### `llmfetcher.swarm.graph.save`

- 受保护状态 / 不变量：每目标路径的替换串行（`_SAVE_LOCKS` 119、`_save_lock` 122-138，键为 `Path.resolve()` 138）。注释 116-118 说明理由：Windows 上同一目标的两个 `os.replace` 会争抢报 access denied，语义是 last-writer-wins。
- 获取点与跨度（列全）：池守卫 `lock_pool.py:154-165`（pin，块内只有条目查建与 `_prune`；`destination.resolve()` 在 `execution_graph/graph.py:138` 的 `borrow` 参数里，不进任何临界区）、`execution_graph/graph.py:361-365`（`save` 的写盘块）。
- 锁内 I/O 或阻塞：**有**：362 `destination.parent.mkdir(parents=True, exist_ok=True)`、364 `temporary.write_text(json.dumps(snapshot.to_json(), ...))`（全量序列化 + 写文件）、365 `temporary.replace(destination)`。**没有** `fsync`（对比 `graph_memory/graph_store.py:549`、`context_handlers/linear/handler.py:1069` 与 `context_handlers/retrieved.py:87` 都显式 fsync；前者行号随本轮 `graph_memory/graph_store.py` 的 +1 从 548 移至 549）（observed）。
- 异常与取消路径：`with` 保障释放（`PooledLock.__enter__`/`__exit__`，`lock_pool.py:240-251`；`__enter__` 内 `acquire` 失败会先 `_unpin` 再上抛，244-246）；块内无 `try/finally`，异常时临时文件 `<name>.<uuid>.tmp`（363）不会被清理，会残留（observed 结构 / inferred 后果）。`to_snapshot` 在 360、**在锁外**，所以拓扑锁不与保存锁嵌套（observed）。
- 嵌套获取：业务上无（块内不取其它业务锁）；唯一附带获取是句柄 `__enter__` 里的池守卫（`lock_pool.py:154-165`，叶子），方向为 `llmfetcher.swarm.graph.save → llmfetcher.lockPool.guard`，见「本地边」与根文档 [../LOCK_RELATION.md](../LOCK_RELATION.md)。
- 粒度评估：**偏大**——全量 `json.dumps(snapshot.to_json())` 与写临时文件都在按目标的锁内，而真正需要串行的只有 365 的 `replace`。
- 建议（proposed）：锁只覆盖 365 的 `replace`，把 362-364 移到锁外（临时文件名已用 uuid4 保证唯一，363）。等价性——不同写者的临时文件互不冲突，`os.replace` 本身原子；**风险**——同一目标并发保存时「谁最后落盘」改为取决于 `replace` 竞速，而不再是「谁先取锁」；若调用方依赖后者，需保留现状或给写者编号。另建议补 `fsync`（属持久性，不是粒度）。

### `llmfetcher.swarm.graph.shutdown`

- 受保护状态 / 不变量：`_shutdown_requested`（`execution_graph/graph.py:240`）是无互斥的 `Event`；注释 239 声明「调度器观察它而不共享拓扑状态」。
- 获取点与跨度：无 `with` 块。`set()` 在 600（在 601 取拓扑锁**之前**）、`clear()` 在 1782（`run()` 开头）、`is_set()` 在 1862、1891、2017——都在锁外。
- 锁内 I/O 或阻塞：无。`run()` 里 2021-2025 的 `wait(running, timeout=0.5, return_when=FIRST_COMPLETED)` 是 `concurrent.futures.wait`（0.5 s 超时轮询），**不在任何锁内**。
- 异常与取消路径：无锁，不适用。
- 嵌套获取：无。
- 粒度评估：紧凑。注意 600 的 `set()` 与 601-603 的拓扑清理是两个动作，中间态是「已置位但 `_scheduler_active` 仍为真」（observed）；语义由 1862 与 1872-1875 的二次检查兜住。
- 建议（proposed）：保持现状。若追求严格原子，可把 600 合并进 601-603 的块；等价性——`Event.set()` 不阻塞；风险——三个 `is_set()` 读点都在锁外，合并后收益有限。

### `llmfetcher.swarm.graph.executor`

- 受保护状态 / 不变量：不是互斥锁，而是「每 `run()` 一个 `ThreadPoolExecutor`（1859-1861）+ `running*` 映射（1998-2002）+ `Future`」，并发上限 `max_concurrency_agents`（1860）。
- 获取点与跨度（列全）：1859-1861（池上下文；按缩进覆盖到 2204，`run()` 的 `return outputs` 在 2205，位于池上下文之外）、1988（`executor.submit`）、2042（`future.result()`）。
- 锁内 I/O 或阻塞：**定向回答原 unresolved (1)**——`outputs[agent_name] = future.result()`（2042）**不在** `with self._topology_lock:` 块内。最近的前一个拓扑块是 2010-2013（`with` 缩进 20、块内 3 行），最近的后一个是 2086-2093；2042 缩进 20，位于 2031 起的 `for future in completed_futures:` 里，与任何拓扑 `with` 均无包含关系（observed，逐块缩进核对）。`wait(running, timeout=0.5, FIRST_COMPLETED)`（2021-2025）同样在锁外。另外 2042 的 `future` 来自 2021 的 `wait` 返回的 `completed_futures`（2031），即已完成 future，`result()` 是取结果而非阻塞等待（inferred，`concurrent.futures.wait` 语义）。
- 异常与取消路径：`with ThreadPoolExecutor(...)`（1859-1861）退出时 `__exit__` 调 `shutdown(wait=True)`，等所有已提交任务结束（inferred，标准库语义）→ 属 join 型等待，但无互斥锁参与，也不与拓扑锁嵌套（到达 2205 的 `return` 时 `with` 已退出）。`AgentRunStopped` 分支（2065-2094）在 2076-2077 取消未完成的 future，再在 2086-2093 取拓扑锁做可达集遍历。
- 嵌套获取：**无**（重点结论保持：`future.result()`、`wait`、池退出都不同时持有拓扑锁）。
- 粒度评估：不适用（无互斥锁）。可记录的风险是池上下文覆盖 1859-2204：若某次 `submit`（1988）抛异常，`__exit__` 会先等已提交任务结束再传播（inferred）。
- 建议（proposed）：无需缩小。若要让「持图锁等待 Agent」这类风险长期可验证，建议在 2021 与 2042 附近加审计断言或测试断言「拓扑锁未被持有」，属工程护栏而非粒度改动。

### `llmfetcher.swarm.taskBus`

- 受保护状态 / 不变量：`_assignments`（`task_bus.py:125`）、`_task_states`（126）、`_reports`（127）、`_inboxes`（128）四个索引的**相关一致性**（注释 456-457）；状态取值见 116 的 `_TERMINAL_STATES` 与 572-590 的状态映射。
- 获取点与跨度（列全，`task_bus.py` 本轮未改动）：178-183（`create_assignment`，183 `notify_all`）、199-206（`claim_assignment`）、245-270（`submit_report`，269 `notify_all`）、290-297（`set_terminal_state`，296 `notify_all`）、324-340（`finalize_unfinished`，340 `notify_all`）、354-356 与 379-381（`fail_unreported_task` / `interrupt_task` 的「已报告就返回」预检）、405-411（`wait_for_reports`，410 `wait(remaining)`）、425-429（`get_assignment`）、440-441（`task_states` 拷贝）、455-466（`to_snapshot`）、546-554（`from_snapshot` 在**新** bus 上安装索引）。
- 锁内 I/O 或阻塞：**有且仅有一处**——`self._condition.wait(remaining)`（410）。`Condition.wait` 先释放底层锁再阻塞、被唤醒后重新取锁，所以 405-411 **不构成持锁等待**（observed 代码 / 标准库语义）。其余块内只有容器操作、`asdict`（462、464）、`TaskReport` 构造（253-265）与 `_normalize_items`（259-262：单字段 2000 字符截断、最多 30 项）——纯 CPU。`notify_all()`（183、269、296、340）不阻塞。
- 异常与取消路径：全部 `with self._condition:` 保障；块内 `raise KeyError/ValueError`（180、202、204、248、250、252、292、428）先释放锁；`wait_for_reports` 的超时退出是 `break`（409）而非异常。
- 嵌套获取：块内不取其它锁（`_normalize_items` 557-569、`_state_for_report_status` 572-590 都是静态方法）→ `taskBus` 是叶子锁。它与图锁的嵌套只发生在反向：图持拓扑锁时调 `to_snapshot`/`task_states`/`get_assignment`/`create_assignment`（见拓扑小节），顺序恒为 `topology → taskBus`。
- 覆盖裂缝（v2 记录的 observed）：`fail_unreported_task`（354-363）与 `interrupt_task`（379-388）都是「锁内预检 `task_id in self._reports` → 出锁 → 再调 `submit_report`」。检查与动作分属两次取锁：两线程并发调同一 `task_id` 时，第二次会在 `submit_report` 的 249-250 抛 `ValueError`，而不是按预检语义返回 `None`（observed 结构 / inferred 后果）。
- 粒度评估：多数块**紧凑**；`submit_report`（245-270）与 `to_snapshot`（455-466）属中等（锁内构造 `TaskReport`、做 `asdict` 深拷贝），无 I/O。
- 建议（proposed）：
  1. `fail_unreported_task`/`interrupt_task` 把「预检 + 提交」合并为一次取锁（在这两个方法内直接实现提交逻辑，或让 `submit_report` 支持 `if_exists="return_none"`）。等价性——语义就是「已报告则返回 None」；风险——须避免与 `submit_report` 的 249-252 校验重复或改变次序。
  2. `to_snapshot`（455-466）锁内只取四个索引的浅拷贝（值是 frozen dataclass：`TaskAssignment` 39、`TaskReport` 67，字段全是 str/float/tuple），把 `asdict`（462、464）移到锁外。等价性——不可变对象在 `asdict` 期间不会被改写；**风险**——若将来给这两个 dataclass 加可变字段（如 list），快照语义会破，需同时约束字段类型。
  3. `submit_report`（253-265）的 `TaskReport` 构造可移到锁外（`recipient=assignment.reply_to` 需先在锁内取 assignment）。等价性——`TaskReport` 只由入参与 `assignment.reply_to` 决定；风险——锁外构造期间任务可能被终结，写入前必须重做 249-252 的校验，否则会写入一个终态之后的报告。收益不大，可选。
