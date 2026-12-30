# context_handlers/LOCK_RELATION.md

- 父文档：[../LOCK_RELATION.md](../LOCK_RELATION.md)
- 范围：`llmfetcher/context_handlers/`；状态 **updated**（v4 同步，静态阅读 + 逐条行号复核；未运行代码、未采样线程、未做线程转储）。
- 本轮核对修订（v4）：工作树 HEAD `5c760dc`（本轮三个提交 `a1ca267`、`a1df811`、`5c760dc`）。本轮 llmfetcher 侧的锁相关改动：`context_handlers/base.py`（`_backoff_outside_lock` 删除 → 新 `_backoff(delay)` 74-90，退避**不再**释放检查点锁）、`context_handlers/linear/handler.py`（新增 `committed_graph_checkpoint(path)` 1216-1242）、`graph_memory/handler.py`（新增纯函数 `stale_graph_generations` 64-97；GC 只删 canonical head 不可达的 generation，head 读不到就跳过清理）、`fetcher_handlers/codex_app_server.py`（新增 active-turn lease 与 connection generation，见根文档 `llmfetcher.codex.turnLease`）、`llmfetcher/lock_pool.py`（私有哨兵 `_MISSING` 82，该文件 ≥79 行整体 +6）。`context_handlers/durable.py`、`context_handlers/storage.py`、`context_handlers/retrieved.py`、`context_handlers/linear/paging.py` 本轮未改动，行号复核一致。**v2/v3 记录的「退避等待在锁外」结论作废**（见下 `llmfetcher.context.checkpoint` 节）。上一版基线为 HEAD `7232830` + v3 未提交改动。
- 不纳入：`llmfetcher/tests/`。

## 清单

| Lock ID | 定义 | 原语 | 实例范围 / 键 | 生命周期 | 证据 |
|---|---|---|---|---|---|
| `llmfetcher.context.checkpoint` | `context_handlers/base.py::checkpoint_lock_key`（34-49）+ `checkpoint_lock`（52-67） | **`PooledLock` 句柄**（`lock_pool.py:208`），底层是每键一把 `RLock`（`lock_pool.py:91`）；池 `_CHECKPOINT_LOCKS` = `LockPool("context_handlers.checkpoint_locks")`（`context_handlers/base.py:31`）；v2 的 `_CHECKPOINT_LOCKS_GUARD` 已删除 | 按 `str(Path(path).resolve())`（`checkpoint_lock_key` 49） | 进程生命周期；**空闲条目按 LRU 淘汰**（上限默认 256，`lock_pool.py:52`；环境变量 `LLMFETCHER_LOCK_POOL_LIMIT`，`lock_pool.py:55`），持有或等待中的条目（`pins > 0`）不淘汰 | observed |
| `llmfetcher.context.retrievedIndex` | `context_handlers/retrieved.py::_index_lock(path)`（65-76） | **`PooledLock` 句柄**，底层每键 `RLock`；池 `_INDEX_LOCKS` = `LockPool("context_handlers.index_locks")`（`context_handlers/retrieved.py:62`）；v2 的 `_INDEX_LOCKS_GUARD` 已删除 | 按索引文件 `Path.resolve()`（`context_handlers/retrieved.py:76`） | 同上（**另一个池**：条目、上限、守卫各自独立） | observed |
| `llmfetcher.context.sqlite` | `context_handlers/storage.py::_connect`（389-404）；`context_handlers/durable.py::connection`（217-238） | SQLite `BEGIN IMMEDIATE` + `PRAGMA busy_timeout`（跨连接/跨进程） | 每数据库文件 | 连接级 / 事务级 | observed |

### `llmfetcher.context.checkpoint`

- 作用：把同一数据库路径的写事务在**进程内**串行化；跨进程依靠 SQLite 的 `BEGIN IMMEDIATE` + busy timeout。
- 键归一化：`checkpoint_lock_key(path)` = `str(Path(path).resolve())`（`context_handlers/base.py:34-49`）；文档 35-48 说明目的——`context.json`、`./context.json` 与指向同一数据库的符号链接必须共用同一把 RLock，否则进程内串行会静默失效、只剩 `BEGIN IMMEDIATE` 兜底。`checkpoint_lock`（52-67）只做 `_CHECKPOINT_LOCKS.borrow(checkpoint_lock_key(path))`（67）；`Path.resolve()`（49）与 `borrow` 本身都不取锁——池守卫只在句柄真正进入时取（`lock_pool.py:154`）→ 文件系统调用不进任何临界区（observed）。
- 句柄语义（v3 新增）：`checkpoint_lock()` 每次返回**新** `PooledLock`（`lock_pool.py:140-151` → 225-228），锁身份是「(池, 键)」而不是句柄对象。句柄是廉价代理，`borrow` 不 pin 任何条目；`__enter__`（240-248）先 `_pin`（241，块内即池守卫）再 `entry.lock.acquire()`（243，**守卫之外**），`__exit__`/`release` 走 `_release_one`（347-357）：先 `entry.lock.release()`（355）再 `_unpin`（357）。因此持有或等待期间 `pins >= 1`，`_prune`（190-205）只淘汰 `pins == 0` 的 LRU 条目 → 同一路径在任一时刻只有一把互斥锁在用（observed 代码结构 / inferred 互斥结论）；同键重入靠底层 `RLock`（91），不靠句柄记忆。
- 获取点（observed）：`context_handlers/durable.py:253`（统一写入口 `_write_transaction`，7 个写方法共用）、`context_handlers/durable.py:267`（`initialize`）；`context_handlers/storage.py:482`（`append_rows`）、`context_handlers/storage.py:593`（`replace_active`）；`context_handlers/linear/handler.py:1020`（`save`）、`context_handlers/linear/handler.py:1105`（`load` 读指针/切库）；`context_handlers/linear/paging.py:47,87`（分页读）；`graph_memory/handler.py:570-572`（`save`，锁对象取自 570）。
- 持锁内动作：连接建立 + `PRAGMA` + `_ensure_schema` + `BEGIN IMMEDIATE` + 写入 + `commit()`（+ `close()`）；写事务跨越整段读-改-写，故**持锁时间 ≈ 连接 + DDL + 事务时间**。**v4 修正**：`replace_checkpoint` 的重命名退避等待**重新回到锁内**（`context_handlers/base.py:74-90`，`time.sleep` 于 90），v2/v3 的「退避在锁外」表述作废；v1 记录的「锁内 sleep」在传锁路径上重新成立，但有界——4 次退避共 0.05+0.1+0.2+0.4 = 0.75 s（`_REPLACE_ATTEMPTS = 5`、`_REPLACE_DELAY = 0.05`，70-71）。
- `replace_checkpoint` 与锁内退避（v4 改写）：签名 `replace_checkpoint(temporary, target, *, lock=None)`（`context_handlers/base.py:93-134`），`lock` 标注为 `PooledLock | None`（97）；重试参数 `_REPLACE_ATTEMPTS = 5`、`_REPLACE_DELAY = 0.05`（70-71）。`PermissionError` 时 133 调 `_backoff(delay)`（74-90）：`delay > 0` 才 `time.sleep(delay)`（89-90），**不释放任何锁**；`delay *= 2` 于 134；第 5 次仍失败则 132 `raise`。`lock` 参数**只被接受、函数体内不再引用**（125-134 无 `lock` 出现）→ 它现在是纯粹的「调用方声明自己持锁」的文档化参数，不再改变行为（observed）。不变量（源码自述 74-90 与 108-113）：**一次跨文件提交（不可变 graph generation 文件 → 数据库 head → 引用它的指针）必须在同一段临界区内完成，退避窗口不得被击穿**；`_backoff` 的 docstring 直接写明释放会「splits the checkpoint commit in half」，并指出 `PooledLock._release_save` 会一次丢掉该键互斥锁的全部重入层。
- 三处 `replace_checkpoint` 调用点仍都传 `lock=checkpoint_lock(target)`（target 均为指针文件路径）：`context_handlers/linear/handler.py:1070`（legacy 指针写）、`context_handlers/linear/handler.py:1323`（durable 指针镜像写；v3 记的 1295 因本文件新增 28 行而 +28）、`graph_memory/graph_store.py:550`（graph generation 写）。**传参不再影响行为**（见上一条），是否持锁完全取决于调用方是否已 `with checkpoint_lock(target)`：
  - **持锁**：`save`（1020-1021 → `_save_locked` 1023-1085 → 1070；durable 分支 1025 → `_save_durable` 1280-1330 → 1323）；`graph_memory/handler.py`（570-572 → `_save_locked` 574-615 → 582 → `graph_memory/graph_store.py:550`）。
  - **不持锁**：`activate_edit`（1332-1344 → `_save_durable` 1280-1330 → 1323）——`store.save_context`（1300 → `context_handlers/durable.py:334`）的 `_write_transaction` 已在 `context_handlers/durable.py:259` 释放数据库键锁，指针锁从未取过（v2/v3 已记，v4 结论不变，行号 +28）。
- 遗留风险（observed 结构）：`PooledLock` 仍代理 `_is_owned`/`_release_save`/`_acquire_restore`（`lock_pool.py:294-296,298-315,317-337`；模块自述 27-31），但**生产代码已无调用者**（全 llmfetcher 扫描：仅 `lock_pool.py` 自身与其测试；v3 记录的两个误传陷阱因此不再有代码路径）。剩余两条：(a) 任何重新引入「退避期间释放检查点锁」的改动都会重新打开 L-01 的跨文件事务窗口，必须同时改写 74-90 与 93-134；(b) `replace_checkpoint` 的 `lock` 参数已惰性，读者若据此认为「传了 lock 就会被正确处理」是误读（源码 118-120 已注明 it is never released here）。
- 退避窗口与 L-01（v4 改写；**v3 该行结论作废**）：v3 写的「最终发布仍以最后一次成功的 `os.replace` 为准」**低估了危害**——真正的损坏不是指针被旧值覆盖（那只是 last-writer-wins），而是：释放窗口内第二个写者提交了更新的 graph generation 与数据库 head，恢复后的旧 rename 又把旧指针发布上去，随后的无条件 GC 把数据库 head 仍引用的**更新 generation 删掉**（`a1ca267` 提交说明即此路径）。v4 的两处修复：①`_backoff` 不再释放锁（74-90）→ 进程内窗口消失；②GC 改为可达性判定（`graph_memory/handler.py:598-610` + 纯函数 `stale_graph_generations` 64-97）：只删「既不是本次发布的 `published`、也不等于 canonical head 所引用文件名」的兄弟 generation；head 读不到（`OSError`/`ValueError`/`sqlite3.Error`，600）时直接 `return True` 跳过清理（604）而不是猜。**generation 名是随机 `uuid4` 十六进制后缀，没有排序依据**（64-97 与 1216-1226 的 docstring 都写明），所以可达性只能读 head（`committed_graph_checkpoint`，`context_handlers/linear/handler.py:1216-1242` → `read_context_metadata` `context_handlers/durable.py:461-468`）。**残留（unresolved）**：读 head（599）与 unlink 循环（605-614）之间仍有窗口——另一个**进程**（或不持该指针锁的同进程写者，例如 `activate_edit` 路径）在此期间提交的新 generation 会被当作孤儿删掉；进程内检查点锁不跨进程。
- 键归一化收口：v1 的 unresolved「所有调用点是否传同一写法」现由「所有写者都经 `checkpoint_lock(path)` → `checkpoint_lock_key` → `resolve()`」收敛（observed，调用点同上）。注意指针键与数据库键（`<pointer>.sqlite3`）仍是**两个不同键**，由「指针 → 数据库」的固定获取顺序覆盖（见下文嵌套获取）。

### `llmfetcher.context.retrievedIndex`

- 保护检索索引文件的读-改-写：`with _index_lock(index_path):`（`context_handlers/retrieved.py:787`）。
- 锁内是否做文件 I/O：是（索引读 788-789 + `_write_text_atomic` 79-91 在同一临界区，经 793/801/803 调用）（observed）。

### `llmfetcher.context.sqlite`

- 写连接 `isolation_level=None`（`context_handlers/storage.py:495,601`；`context_handlers/durable.py:229,231`）→ 显式 `BEGIN IMMEDIATE` / `commit()`。
- 读连接 `mode=ro`（`context_handlers/storage.py:401` 的 URI；`context_handlers/durable.py:231`）+ `timeout`：`storage._connect` 仍固定 `timeout=30`（401、404），`durable.connection` 改为 `timeout=budget/1000`（229、231），随后 `PRAGMA busy_timeout={budget}`（235）覆盖连接级 timeout（SQLite 语义）。
- 等待预算常量（v2 新增，单一来源）：`CONTEXT_WRITE_BUSY_TIMEOUT_MS = 5000`、`CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS = 30000`（`context_handlers/durable.py:19-20`；注释 16-18 说明「例行写快速放弃；建库与 reconcile 可能与整轮压缩扫描同时争锁，保留长预算」）。使用点：`connection` 默认 30000（218）、`_write_transaction` 默认 5000（241）、`initialize` 传 30000（267）、`reconcile` 传 30000（429）、`context_handlers/storage.py` 导入同一常量（22-25）并用于 490、598。
- 这是**唯一**跨进程同步机制；进程内锁不保护其它进程。

## 本地边

| From | Relation | To | 条件 | 源码 | 等级 |
|---|---|---|---|---|---|
| `llmfetcher.context.checkpoint` | acquire-while-held | `llmfetcher.context.sqlite` | 每个写事务：先取检查点锁，再 `BEGIN IMMEDIATE`；durable 侧由 `_write_transaction` 保证「锁 → 连接 → BEGIN」次序 | `context_handlers/durable.py:253-254`；`context_handlers/storage.py:482,496,593,602` | observed |
| `llmfetcher.context.checkpoint` | hold-across-wait（自持，同键；**不再释放**） | 自身 | v4：`replace_checkpoint` 遇 `PermissionError` 的退避在**仍持有**该键互斥锁时 `time.sleep`（`context_handlers/base.py:89-90`）；v3 的 `_release_save`→`sleep`→`_acquire_restore` 路径已删除，不再有 release/reacquire 窗口，代价是持锁时间上界 +≤0.75 s | `context_handlers/base.py:74-90,126-134` | observed |
| `llmfetcher.context.checkpoint` | acquire-while-held（读路径） | `llmfetcher.context.sqlite` | GC 的可达性读：`graph_memory/handler.py:599`（位于 570-572 的指针锁内）→ `context_handlers/linear/handler.py:1240` → `context_handlers/durable.py:461-468`（指针 `read_text` 463 + durable `metadata()`，内部另开 ro 连接）；legacy 指针只读 JSON、不碰 SQLite | `graph_memory/handler.py:598-604`；`context_handlers/durable.py:461-468` | observed |
| （无反向边） | — | — | 只读路径不取 `checkpoint_lock`（`storage.py` 的 `read_*` 直连 `mode=ro`）→ 读不阻塞写（WAL，注释 485） | `context_handlers/storage.py:401,485-486` | observed |
| `llmfetcher.context.checkpoint` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池、同线程；守卫是 `RLock`（`lock_pool.py:116`）。`release()` 后 `_unpin` 取守卫（355-357）；同键重入时 `_pin`（241）也在仍持有该键互斥锁时取守卫；`_is_owned`/`_release_save` 经 `_resolve`/`_pin`（292、308）同理。反向未见（守卫内不取任何池化互斥锁）→ 跨边界权威记录在 [../LOCK_RELATION.md](../LOCK_RELATION.md) | `lock_pool.py:153-165,167-176,178-188,347-357`；`context_handlers/base.py:67` | observed |
| `llmfetcher.context.retrievedIndex` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池、同线程；**另一池**的守卫（`context_handlers.index_locks`），机制同上，反向未见 | `lock_pool.py:153-176,347-357`；`context_handlers/retrieved.py:76` | observed |

## 风险 / 覆盖

- （已收口）键归一化：所有写者统一经 `checkpoint_lock_key`（`context_handlers/base.py:34-49`）→ `resolve()`，v1 的「同一数据库不同写法拿到两把锁」风险由函数化归一化处理（observed，调用点逐个核对）；指针键与数据库键仍是两把锁，由固定获取顺序覆盖。
- 检查点锁池（`_CHECKPOINT_LOCKS`，`context_handlers/base.py:31`）与索引锁池（`_INDEX_LOCKS`，`context_handlers/retrieved.py:62`）**已改为有界池**（v3）：`_prune`（`lock_pool.py:190-205`）在 `len(entries) > limit` 时按最近最少使用淘汰 `pins == 0` 的条目；v2 记录的「无淘汰、每个新路径新增一项」结论**作废**。仍成立的两条边界：(a) 上限默认 256（`lock_pool.py:52`，可用 `LLMFETCHER_LOCK_POOL_LIMIT` 覆盖，55；每池在模块导入时各读一次，`lock_pool.py:113`），(b) 上限**不是硬上界**——找不到空闲候选时 `_prune` 直接返回（202-203），全部条目都在用或等待中时池会超过上限（observed 结构）。条目数、真实淘汰频次未测（inferred 边界，未做运行时采样）。
- 写事务持锁期间包含连接建立、PRAGMA/DDL 与 Python 侧序列化（observed）。
- `_backoff`（`context_handlers/base.py:74-90`）不再触碰锁：只做 `if delay > 0: time.sleep(delay)`（89-90）。`PooledLock` 的 `_is_owned`/`_release_save`/`_acquire_restore` 代理（`lock_pool.py:294-337`）保留但无生产调用者；若将来有人用 `_release_save` 做退避，会一次丢掉该键 RLock 的全部重入层（`context_handlers/base.py:77-79` 注释）→ 重新打开 L-01 窗口（unresolved 未来风险）。
- （v2 已记）`save_context` 每次进入都先调 `self.initialize()`（`context_handlers/durable.py:333`）→ **每次保存**都多一次 `checkpoint_lock` 取放（267-275）与一次 `sqlite_master` 查询（268）；属可优化点（observed）。
- （仍在）`activate_edit`（`context_handlers/linear/handler.py:1332-1344`）不取指针锁：指针文件的 `os.replace`（1323）在该路径上没有指针锁保护（observed 结构 / inferred 后果）。
- 仍未做：运行时实例数、持锁时长、跨进程竞争实测；GC 的跨进程窗口（见上「退避窗口与 L-01」）无测试覆盖，本轮新增的 `tests/test_graph_generation_gc.py` 只覆盖单进程可达性判定。

## 临界区与锁粒度

- 本轮（v4 同步）对象：`context_handlers/base.py`、`context_handlers/linear/handler.py`、`graph_memory/handler.py`、`llmfetcher/lock_pool.py`（+6）；为把 `llmfetcher.context.checkpoint` 与 `llmfetcher.context.retrievedIndex` 的获取点列全，另复核了 `context_handlers/durable.py`、`context_handlers/storage.py`、`context_handlers/retrieved.py`、`context_handlers/linear/paging.py`、`graph_memory/graph_store.py`（本轮未改动，行号一致）。
- 方法：静态阅读 + 按缩进计算的块范围（未运行代码、未做线程转储）。跨度写作「起始行-块末行」；`with a, b:` 的块从该行算到缩进退出的最后一行。
- **不作运行时结论**：不给出实例数、持锁时长或吞吐，也不声称无死锁。
- 「粒度评估」三档：紧凑 / 偏大（含 CPU 重活或 O(n) 拷贝）/ 含阻塞风险（锁内有 I/O、等待或 sleep）。

| Lock ID | 受保护状态 | 获取点 | 临界区跨度 | 锁内 I/O 或阻塞 | 粒度评估 | 证据 |
|---|---|---|---|---|---|---|
| `llmfetcher.context.checkpoint` | 同一路径的写事务串行（键 = 解析后路径，`context_handlers/base.py:49`；池 `_CHECKPOINT_LOCKS` 31）+ 读写互斥（分页读与指针写共用同一把锁） | `context_handlers/base.py:67`（`borrow`，不取锁；池守卫在 `lock_pool.py:154-165`，块内只有 dict 操作）；业务获取点：`context_handlers/durable.py` 253, 267、`context_handlers/storage.py` 482, 593、`context_handlers/linear/handler.py` 1020, 1105、`context_handlers/linear/paging.py` 47, 87、`graph_memory/handler.py` 570 | `lock_pool.py` 154-165（pin）、168-176（unpin）；`context_handlers/durable.py` 253-259（真实跨度 = 调用方块：334-382、386-390、394-399、402-407、410-420、424-425、429-432）、267-275；`context_handlers/storage.py` 482-524、593-619；`context_handlers/linear/handler.py` 1020-1021（真实跨度 = `_save_locked` 1023-1085）、1105-1110；`context_handlers/linear/paging.py` 47-60、87-99；`graph_memory/handler.py` 570-572（真实跨度 = `_save_locked` 574-615） | **有**：`mkdir`+`sqlite3.connect`（`context_handlers/storage.py:403-404`；`context_handlers/durable.py:229-231`）、`PRAGMA journal_mode/synchronous/busy_timeout`（`context_handlers/storage.py:486,489-491,596-599`；`context_handlers/durable.py:234-236,273-274`）、`_ensure_schema`（492,600）、`BEGIN IMMEDIATE`（496,602,254，可等 busy timeout）、`commit()`（519,614,259）、`executescript(CONTEXT_SCHEMA)`（275，脚本自带 `BEGIN IMMEDIATE`，见 `context_handlers/durable.py:24`）、`fsync`（`context_handlers/linear/handler.py:1069,1322`、`graph_memory/graph_store.py:549`）、`os.replace`（`context_handlers/base.py:128`，重试 126-134）、**退避 `time.sleep`（`context_handlers/base.py:90`，v4 起在锁内，≤0.75 s）**、GC 的可达性读（`graph_memory/handler.py:599` → `context_handlers/durable.py:461-468`，指针 `read_text` + SQLite 读） | **偏大 / 含阻塞风险**（持锁时间 ≈ 连接 + DDL + 事务 + fsync + 有界退避 ≤0.75 s） | observed |
| `llmfetcher.context.retrievedIndex` | 归档索引文件的读-改-写（`context_handlers/retrieved.py:785-806`） | 76（`borrow`，不取锁；池守卫 `lock_pool.py:154-165`）, 787 | `lock_pool.py` 154-165, 168-176；`context_handlers/retrieved.py` 787-806 | **有**：`exists`+`read_text`（788-789）、`mkdir`+`mkstemp`+`fsync`+`os.replace`（79-91，经 793/801/803 调用） | **偏大 / 含阻塞风险** | observed |
| `llmfetcher.context.sqlite` | 跨进程写串行（`BEGIN IMMEDIATE` + busy timeout），本仓库唯一跨进程机制 | `BEGIN IMMEDIATE` 于 `context_handlers/durable.py:254`（统一 `_write_transaction`，7 个写方法共用）与 `context_handlers/durable.py:275`（`initialize` 的 schema 脚本，脚本内 24）；`context_handlers/storage.py` 496, 602 | durable 侧 = 各写方块的 yield 区间 334-382、386-390、394-399、402-407、410-420、424-425、429-432；storage 侧 496-519（内层 try 497-522）与 602-614（内层 603-617） | **有**：`BEGIN IMMEDIATE` 本身即阻塞点，上限由 busy timeout 决定——例行写 5000 ms（`context_handlers/durable.py:19`；`context_handlers/storage.py:490,598`），`initialize`（267）与 `reconcile`（429）30000 ms（`context_handlers/durable.py:20`） | 不可避免（跨进程唯一串行点）；**进程内 `checkpoint_lock` 现覆盖 8/8 个 durable 写入口**（7 个经 `_write_transaction` + `initialize` 在 267 直接取锁）→ v1 的覆盖缺口已闭合 | observed（设置值）/ inferred（有效等待值） |

### `llmfetcher.context.checkpoint`

- 受保护状态 / 不变量：(a) 同一数据库/指针路径的写事务在进程内串行（键 `checkpoint_lock_key`，`context_handlers/base.py:49`，池 `_CHECKPOINT_LOCKS` 31；底层互斥体是每键 `RLock`，`lock_pool.py:91`）；(b) 乐观版本校验——`head.revision != expected_revision` 抛 `ContextConflictError`（`context_handlers/durable.py:343-344`），成功后 `revision+1`（373）；(c) 指针文件与图文件的「成对事务边界」（`graph_memory/handler.py` 579-581 注释，582-588 调用）；(d) **v4 新增不变量**——一次跨文件提交（不可变 graph generation 文件 → 数据库 head → 引用它的指针）必须在同一段临界区内完成，退避窗口不得被击穿：`replace_checkpoint` 的每次 `os.replace`（128）与每次退避 `time.sleep`（90）都在锁内（`context_handlers/base.py:74-90,108-113` 注释）。
- 获取点与跨度（列全）：
  - `lock_pool.py` 154-165（`_pin`，池守卫，块内只有 `OrderedDict` 读写 + `_prune`）与 168-176（`_unpin`）；`context_handlers/base.py:67` 只做 `borrow`，不进任何临界区；`Path.resolve()` 在 49。
  - `context_handlers/durable.py` 253-259（`_write_transaction`：253 一行同时取锁与开写连接，254 `BEGIN IMMEDIATE`，256 `yield`，257-258 `except BaseException: rollback; raise`，259 `commit()`）。真实持锁区间 = 调用方块：`save_context` 334-382（本家族最长）、`begin_compaction` 386-390、`begin_attempt` 394-399、`finish_attempt` 402-407、`generated` 410-420、`terminate` 424-425、`reconcile` 429-432。
  - `context_handlers/durable.py` 267-275（`initialize`：不经 `_write_transaction`，注释 262-265 给出理由——它要设 `journal_mode=WAL` 再跑自带事务的 schema 脚本；仍取 `checkpoint_lock` 以免与写者竞争，使用 30000 ms 预算）。
  - `context_handlers/storage.py` 482-524（`append_rows`）、593-619（`replace_active`）。
  - `context_handlers/linear/handler.py` 1020-1021（`save`，块内单行 `return self._save_locked(...)`，真实跨度 = `_save_locked` 1023-1085）、1105-1110（`load` 读指针 / 切到 durable 存储）。
  - `context_handlers/linear/paging.py` 47-60、87-99（**分页读也取这把锁**，注释 45-46 给出理由：Windows 上读句柄会让 `os.replace` 报 access denied）。
  - `graph_memory/handler.py` 570-572（块内单行 `_save_locked`，真实跨度 = 574-615：图文件落盘 + 上下文落盘 + 可达性 GC）。
- 锁内 I/O 或阻塞：**有，可分四层**。
  1. 连接与 DDL：`storage._connect`（483/594 → 403 `mkdir`、404 `connect(timeout=30)`）；`PRAGMA journal_mode=WAL`（486/596）、`PRAGMA busy_timeout=5000`（489-491/597-599）、`_ensure_schema`（492/600 → 407-436 的 `CREATE ... IF NOT EXISTS`）。durable 侧 `connection()` 在 229-231 开连接、234-236 设 `foreign_keys`/`busy_timeout`/`synchronous=FULL`；`initialize` 在 273-275 设 `journal_mode`/`synchronous` 并 `executescript(CONTEXT_SCHEMA)`（脚本自带 `BEGIN IMMEDIATE`，见 24）。
  2. 事务起点：`BEGIN IMMEDIATE`（496 / 602 / 254）——跨进程等写锁，等待上限受 busy timeout 约束（例行写 5000 ms、`initialize`/`reconcile` 30000 ms），**等待期间持有进程内互斥锁**（池化句柄所代理的 `RLock`，`lock_pool.py:91`；等待发生在池守卫之外，`lock_pool.py:241-243`）。
  3. Python 侧序列化：`save_context` 的 `json.loads`（352、355、361）与 `_json(handler_state)`（374）、`_json(plan)`/`_json(boundary)`（377）都在块内；storage 的 payload 由调用方在锁外序列化（`context_handlers/linear/handler.py:1303-1305`）。
  4. 提交与关闭：`commit()`（519 / 614 / 259）；durable 路径 236 设 `PRAGMA synchronous=FULL` → 提交会 fsync；`connection()` 的 `finally: close()`（238）在锁内（`with A, B:` 先退 B）；`save_context` 提交后仍在同一锁内 `return self._head(connection)`（380）。
  另有一处**锁内**等待（v4 起）：`replace_checkpoint`（`context_handlers/base.py:93-134`）在 `PermissionError` 时按 `_REPLACE_ATTEMPTS=5`、`_REPLACE_DELAY=0.05`（70-71）指数退避（134 `delay *= 2`），退避经 `_backoff`（74-90）在**仍持有该互斥锁**的情况下 `time.sleep`（90），累计上界 0.75 s。因此本家族的最坏持锁时间 = 事务时间 + 0.75 s；不再有「释放窗口内条目被淘汰」的问题（旧 `_release_save` 补 pin 的路径已无调用者）。
- 异常与取消路径：storage 两个写方法用 `try/except Exception: rollback; raise`（520-522、615-617）+ `finally: close()`（523-524、618-619），`with checkpoint_lock` 保证任何异常（含 `BaseException`）都释放进程内锁；durable 统一在 `_write_transaction` 内 `except BaseException: rollback; raise`（257-258），`connection()` 的 `finally: close()`（238）保证连接关闭；`save_context` 的提前返回分支（342 与 `generated` 的 417）先 `rollback()` 再 `return`，锁随 `with` 释放。
- 嵌套获取：两种形态。
  - 同族不同键（指针路径 → 数据库路径）：`context_handlers/linear/handler.py` 1020 取 `checkpoint_lock(<指针>)` 后，legacy 分支 1030 → 1346 `_save_sqlite_rows` → `storage.append_rows`/`replace_active` 再取 `checkpoint_lock(<指针>.sqlite3)`（`context_handlers/storage.py:482,593`）；durable 分支 1025 → 1300 `store.save_context` → 334 `_write_transaction` 再取数据库键（`context_handlers/durable.py:253`）。顺序恒为「指针 → 数据库」，静态未见反向（observed）。
  - 同键重入：`graph_memory/handler.py` 570-571 取锁后 → 584-588 `self.linear.save(target, ...)` → `context_handlers/linear/handler.py` 1020 再取同一键，靠 `RLock` 重入（observed）；`context_handlers/durable.py` 333 先 `initialize()`（267 取同键、275 释放）再 334 取同键，是同线程顺序取放（observed）。
  - 例外：`activate_edit`（`context_handlers/linear/handler.py:1332-1344`）直接调 `_save_durable`（1280-1330），**不**先取指针锁 → 1323 的指针 `replace_checkpoint` 在没有指针锁的情况下执行（observed）→ 指针文件替换并非在所有路径上都被指针锁保护（后果 inferred：并发 `save` 与 `activate_edit` 会对同一目标做 `os.replace`，退回首段 `context_handlers/base.py:126-134` 的重试路径）。
- 粒度评估：**偏大 / 含阻塞风险**——临界区含「连接建立 + PRAGMA/DDL + 事务 + commit(fsync) + close」，其中只有事务体是不变量真正需要的；**v4 起唯一的显式等待（重命名退避 sleep）重新在锁内**，但被 5 次尝试与 0.05 s 起始延迟封顶（≤0.75 s），换来「跨文件提交不被击穿」这一不变量（`context_handlers/base.py:74-90`）。v3 的池化没有改变粒度，只改了锁对象的构造与淘汰策略（文件 I/O 全部仍在临界区内）。
- 建议（proposed）：
  1. 把连接建立与 PRAGMA/DDL 移到取锁之前（`context_handlers/storage.py` 483-495、594-601）：等价性——DDL 全是 `IF NOT EXISTS` 幂等语句，`journal_mode=WAL` 是库级持久属性；风险——两线程并发执行 `PRAGMA journal_mode=WAL` 时可能直接得到 `database is locked` 而不是等待，需实测（本轮未验证）。durable 侧 253 的 `with A, B:` 要拆成「锁内开连接」以外的结构，属同类改动、影响面更大。
  2. 为每个数据库路径缓存「schema 已就绪」标记，使 `_ensure_schema`（492/600）与**每次** `save_context` 里的 `initialize()`（333 → 267-275）不必重复执行；等价性——schema 静态；**风险**——`initialize` 还承担「已有库但版本不符就报错」的校验（270-272），短路会丢该校验，必须保留首次检查。
  3. `save_context` 374 的 `_json(handler_state)` 可由调用方预先序列化后传入；等价性——同一 dict 的 `json.dumps` 结果确定；风险——调用方必须传快照副本，否则锁外序列化可能读到被并发改写的 `handler_state`。
  4. **不要**把锁缩到 commit 之前：乐观版本校验（343-344、349-350、373）依赖「读-判-写-提交」在同一临界区内完成；中途释放后进程内并发写者只能靠 SQLite busy timeout 兜底。
  5. 分页读（`context_handlers/linear/paging.py` 47、87）理论上可只把 `read_text` 指针留在锁内、把读库移出；风险——会重新引入注释 45-46 描述的 Windows replace 冲突，**建议保持现状**。
  6. `replace_checkpoint` 的 `lock` 参数已惰性（125-134 不再引用它）。建议二选一：把它改成显式断言「`lock is None or lock._is_owned()`」，或干脆删除该参数并让三个调用点只依赖外层 `with checkpoint_lock(target)`。等价性——行为不变（当前传参与否都不影响退避）；风险——断言版会让「持 A 传 B」在断言处失败而非静默通过（当前 1323 那条路径本就不持锁，会直接触发断言失败，需先决定是否让 `activate_edit` 也取指针锁）。

### `llmfetcher.context.retrievedIndex`

- 受保护状态 / 不变量：归档索引文件（每归档目录一个 `INDEX.md`）的读-改-写；键为 `path.resolve()`（`context_handlers/retrieved.py:76`，池 `_INDEX_LOCKS` 62，句柄代理 `lock_pool.py:208`）。不变量：同一 `filename` 在索引里只保留一行（790-799 的替换分支），行格式见 786。
- 获取点与跨度（列全）：池守卫 `lock_pool.py:154-165`（块内只有 1 次条目查建与 `_prune`；`path.resolve()` 在 `context_handlers/retrieved.py:76` 的 `borrow` 参数里，不进任何临界区）；业务临界区只有 787-806（`_update_index`）。
- 锁内 I/O 或阻塞：**有**。788 `index_path.exists()`、789 `read_text`，以及 793/801/803 三处 `_write_text_atomic` → 81 `mkdir`、82 `mkstemp`、84-87 `fdopen`+`write`+`flush`+`os.fsync`、88 `os.replace`、89-91 `finally` 清理临时文件。
- 异常与取消路径：`with` 保障释放（`PooledLock.__enter__`/`__exit__`，`lock_pool.py:240-251`；`__enter__` 内 `acquire` 失败会先 `_unpin` 再上抛，244-246）；`_write_text_atomic` 的 `finally`（89-91）清理临时文件后异常继续上抛；800 的提前 `return` 也正常释放。
- 嵌套获取：块内不取别的业务锁（`_write_text_atomic` 不取锁）；唯一附带获取是句柄 `__enter__` 里的池守卫（`lock_pool.py:154-165`，叶子），方向为 `llmfetcher.context.retrievedIndex → llmfetcher.lockPool.guard`，见「本地边」。
- 粒度评估：**偏大 / 含阻塞风险**——整个 read-modify-write 加 `fsync` 都在锁内；`fsync` 是其中无法缩短的磁盘同步。
- 建议（proposed）：(a) 只锁「读旧文件 + 计算新文本」而把 `_write_text_atomic` 移出锁外会引入丢失更新（两次追加互相覆盖）→ **不可取**；(b) 可缩小的是 `fsync`：锁内写临时文件、锁外 `fsync`+`replace`，等价性——同一进程内不会有两个写者同时进入读-改-写段，风险——`replace` 顺序可能与锁内顺序不同，且 Windows 上并发 replace 同一目标仍会 access denied（同类说明见 `execution_graph/graph.py:125-128`），收益不确定；(c) 根治方案是让每个归档项写自己的文件、索引改为追加清单，属结构改动，不在本轮。**结论：保持现状，仅记录 `fsync` 在锁内。** v3 轮该文件的锁相关改动只有池化（`_INDEX_LOCKS_GUARD` → `LockPool`），业务临界区行号已随文件增长整体平移（778-797 → 787-806）；v4 轮该文件未改动，行号复核一致，粒度结论不变（observed）。

### `llmfetcher.context.sqlite`

- 受保护状态 / 不变量：跨连接/跨进程的单写者语义（`BEGIN IMMEDIATE`）。进程内目标与 `llmfetcher.context.checkpoint` 重叠（同一事务），但两者不是同一机制：SQLite 锁跨进程有效，进程内 RLock 只在本进程有效。
- 获取点（列全）：`context_handlers/durable.py` 254（`_write_transaction`，7 个写方法共用）、`context_handlers/durable.py` 275（`initialize` 的 schema 脚本，脚本内自带 `BEGIN IMMEDIATE`/`COMMIT`，见 24）；`context_handlers/storage.py` 496（`append_rows`）、602（`replace_active`）。
- 临界区跨度：durable 侧 = 各写方块的 yield 区间（334-382、386-390、394-399、402-407、410-420、424-425、429-432；提交/回滚都在 `_write_transaction` 的 257-259）；storage 侧 496-519 与 602-614（内层 `try/except` 497-522、603-617）。
- 锁内 I/O 或阻塞：**有**——`BEGIN IMMEDIATE` 本身就是阻塞点。等待上限现为常量（单一来源）：例行写 `CONTEXT_WRITE_BUSY_TIMEOUT_MS = 5000`（`context_handlers/durable.py:19`；`context_handlers/storage.py:490,598` 用同一常量），`initialize`（267）与 `reconcile`（429）用 `CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS = 30000`（`context_handlers/durable.py:20`）。`connection()` 的 `connect(timeout=budget/1000)`（229、231）+ `PRAGMA busy_timeout={budget}`（235）→ 生效等待值 = busy_timeout（设置值 observed，有效等待值 inferred）。storage 的 `_connect` 仍固定 `timeout=30`（401、404），其后 `PRAGMA busy_timeout=5000`（490、598）覆盖连接级 timeout。
- 异常与取消路径：storage 内层 `try/except Exception: rollback`（520-522、615-617）；durable 侧统一由 `_write_transaction` 的 `except BaseException: rollback; raise`（257-258）覆盖全部 7 个写方法；若在 `BEGIN` 与内层逻辑之间被打断，`connection()` 的 `finally: close()`（238）会隐式回滚；`initialize` 的 schema 脚本自带事务，异常时由脚本层回滚（observed）。
- 覆盖缺口（**v1 的 observed 结论已闭合**）：v1 记录「8 个 durable 写方法里只有 `initialize`（226）与 `save_context`（293）取进程内 `checkpoint_lock`，`terminate` 等只靠 SQLite 锁」。v2 起改为统一写入口 `_write_transaction`（240-259），v3 未变：`save_context`（334）、`begin_compaction`（386）、`begin_attempt`（394）、`finish_attempt`（402）、`generated`（410）、`terminate`（424）、`reconcile`（429）全部经它取锁，加上 `initialize`（267 自行取锁）= **8/8 覆盖**（observed）。
- 嵌套获取：`checkpoint_lock → BEGIN IMMEDIATE`（见「本地边」）；SQLite 侧不涉及第二把 Python 锁。`save_context` 333 → `initialize`（267 取锁、275 释放）→ 334 再取锁，属同线程顺序取放，不构成两把锁的嵌套（observed）。
- 粒度评估：跨进程串行的必要代价，不可省；等待上限已按用途分层（例行 5 s / 建库与 reconcile 30 s），v1 记录的「5000 vs 30000 不一致」现在有单一常量来源与用途注释（`context_handlers/durable.py:16-20`，observed）。
- 建议（proposed）：保持现有预算分层。若将来调整，注意调大 routine 预算会让持锁线程更久阻塞同检查点的其它写者，调小 archive 预算会让压缩/reconcile 更早失败（inferred）。v1 建议 (a)「让那六个写方法也走 `checkpoint_lock`」已由 `_write_transaction` 落地（observed）；其风险提示（若存在「先取 SQLite 写锁、再取 checkpoint 锁」的路径就形成顺序倒置）本轮仍未穷尽全部调用方，保持 unresolved。

### 定向结论（v1 unresolved 的结算）

- v1 unresolved (2)「检查点写事务临界区跨度与可缩小性」已按统一入口重算：durable 侧**只有一处**取锁点 `_write_transaction`（`context_handlers/durable.py:240-259`），持锁区间上界由调用方决定——最长仍是 `save_context` 334-382；`initialize` 为 267-275 且不经 `_write_transaction`。storage 侧仍是 482-524（`append_rows`，事务体 496-519）与 593-619（`replace_active`，事务体 602-614）。
- 是否可缩小：事务体（`BEGIN IMMEDIATE` → `commit()`）**不可拆**，拆开就失去进程内乐观版本校验的原子性；可移出锁外的是连接建立 + PRAGMA/DDL（`context_handlers/storage.py` 483-495、594-601）与 `_json(handler_state)` 序列化（`context_handlers/durable.py:374`）；`save_context` 里 380 的 `self._head(connection)` 在 `with` 内且连接先于锁关闭，外移需重排结构（结构改动）。
  - v1 的「锁内 `time.sleep`」**结算被 v4 推翻**：退避等待现在由 `_backoff`（`context_handlers/base.py:74-90`）在**仍持有**检查点锁时执行（`time.sleep` 90），上界 0.75 s（70-71 的 5 次尝试 / 0.05 s 起始）；三个调用点（`context_handlers/linear/handler.py:1070,1323`、`graph_memory/graph_store.py:550`）仍传 `lock=checkpoint_lock(target)`，但该参数已惰性；`activate_edit`（1332-1344）路径仍未持指针锁（observed）。取舍理由见 `context_handlers/base.py:74-90`：宁可多持有 ≤0.75 s，也不让跨文件提交被击穿。
  - 仍未结算：运行时持锁时长与跨进程竞争频率（未测量）；`activate_edit` 不取指针锁的结构性问题（v1 已记，v4 仍在，`context_handlers/linear/handler.py:1332-1344` → 1323）；「先 SQLite 写锁再取 checkpoint 锁」的调用方是否穷尽（unresolved）。v3 新增未结算：两个池的真实条目数/淘汰频次，以及「全部条目都在用时池超过上限」的实际影响（未做运行时采样）。v4 新增未结算：GC 的「读 head → unlink」跨进程窗口（`graph_memory/handler.py:599` vs 605-614），进程内检查点锁不跨进程；`replace_checkpoint` 的惰性 `lock` 参数是否保留。
