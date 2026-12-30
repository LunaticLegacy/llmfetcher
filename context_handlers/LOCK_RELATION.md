# context_handlers/LOCK_RELATION.md

- 父文档：[../LOCK_RELATION.md](../LOCK_RELATION.md)
- 范围：`llmfetcher/context_handlers/`；状态 **updated**（v3 同步，静态阅读 + 逐条行号复核；未运行代码、未采样线程、未做线程转储）。
- 本轮核对修订（v3）：工作树 HEAD `7232830` + 未提交改动。本轮改动 `context_handlers/base.py`（检查点锁改为 `LockPool` 池化、旧守卫删除）、`context_handlers/retrieved.py`（索引锁同上）、`graph_memory/graph_store.py`（`replace_checkpoint(..., lock=lock)` + `PooledLock` 类型注释，新增一行 import 使该文件行号整体 +1）、**新增** `llmfetcher/lock_pool.py`。v2 轮改动（`context_handlers/durable.py`、`context_handlers/storage.py`、`context_handlers/linear/handler.py`、`graph_memory/handler.py`、`fetcher_handlers/codex_app_server.py`、`rag_module_tlb/core.py`）本轮未再改动，只复核行号；`context_handlers/linear/paging.py`、`swarm_module/` 中非 `_SAVE_LOCKS` 部分与根文档其余家族同样只复核。上一版基线同为 HEAD `7232830` + v2 未提交改动。
- 不纳入：`llmfetcher/tests/`。

## 清单

| Lock ID | 定义 | 原语 | 实例范围 / 键 | 生命周期 | 证据 |
|---|---|---|---|---|---|
| `llmfetcher.context.checkpoint` | `context_handlers/base.py::checkpoint_lock_key`（34-49）+ `checkpoint_lock`（52-68） | **`PooledLock` 句柄**（`lock_pool.py:202`），底层是每键一把 `RLock`（`lock_pool.py:85`）；池 `_CHECKPOINT_LOCKS` = `LockPool("context_handlers.checkpoint_locks")`（`context_handlers/base.py:31`）；v2 的 `_CHECKPOINT_LOCKS_GUARD` 已删除 | 按 `str(Path(path).resolve())`（`checkpoint_lock_key` 49） | 进程生命周期；**空闲条目按 LRU 淘汰**（上限默认 256，`lock_pool.py:52`；环境变量 `LLMFETCHER_LOCK_POOL_LIMIT`，`lock_pool.py:55`），持有或等待中的条目（`pins > 0`）不淘汰 | observed |
| `llmfetcher.context.retrievedIndex` | `context_handlers/retrieved.py::_index_lock(path)`（65-76） | **`PooledLock` 句柄**，底层每键 `RLock`；池 `_INDEX_LOCKS` = `LockPool("context_handlers.index_locks")`（`context_handlers/retrieved.py:62`）；v2 的 `_INDEX_LOCKS_GUARD` 已删除 | 按索引文件 `Path.resolve()`（`context_handlers/retrieved.py:76`） | 同上（**另一个池**：条目、上限、守卫各自独立） | observed |
| `llmfetcher.context.sqlite` | `context_handlers/storage.py::_connect`（389-404）；`context_handlers/durable.py::connection`（217-238） | SQLite `BEGIN IMMEDIATE` + `PRAGMA busy_timeout`（跨连接/跨进程） | 每数据库文件 | 连接级 / 事务级 | observed |

### `llmfetcher.context.checkpoint`

- 作用：把同一数据库路径的写事务在**进程内**串行化；跨进程依靠 SQLite 的 `BEGIN IMMEDIATE` + busy timeout。
- 键归一化：`checkpoint_lock_key(path)` = `str(Path(path).resolve())`（`context_handlers/base.py:34-49`）；文档 35-48 说明目的——`context.json`、`./context.json` 与指向同一数据库的符号链接必须共用同一把 RLock，否则进程内串行会静默失效、只剩 `BEGIN IMMEDIATE` 兜底。`checkpoint_lock`（52-68）只做 `_CHECKPOINT_LOCKS.borrow(checkpoint_lock_key(path))`（68）；`Path.resolve()`（49）与 `borrow` 本身都不取锁——池守卫只在句柄真正进入时取（`lock_pool.py:148`）→ 文件系统调用不进任何临界区（observed）。
- 句柄语义（v3 新增）：`checkpoint_lock()` 每次返回**新** `PooledLock`（`lock_pool.py:134-145` → 219-222），锁身份是「(池, 键)」而不是句柄对象。句柄是廉价代理，`borrow` 不 pin 任何条目；`__enter__`（234-242）先 `_pin`（235，块内即池守卫）再 `entry.lock.acquire()`（237，**守卫之外**），`__exit__`/`release` 走 `_release_one`（341-351）：先 `entry.lock.release()`（349）再 `_unpin`（351）。因此持有或等待期间 `pins >= 1`，`_prune`（184-199）只淘汰 `pins == 0` 的 LRU 条目 → 同一路径在任一时刻只有一把互斥锁在用（observed 代码结构 / inferred 互斥结论）；同键重入靠底层 `RLock`（85），不靠句柄记忆。
- 获取点（observed）：`context_handlers/durable.py:253`（统一写入口 `_write_transaction`，7 个写方法共用）、`context_handlers/durable.py:267`（`initialize`）；`context_handlers/storage.py:482`（`append_rows`）、`context_handlers/storage.py:593`（`replace_active`）；`context_handlers/linear/handler.py:1020`（`save`）、`context_handlers/linear/handler.py:1105`（`load` 读指针/切库）；`context_handlers/linear/paging.py:47,87`（分页读）；`graph_memory/handler.py:534-535`（`save`，锁对象取自 533）。
- 持锁内动作：连接建立 + `PRAGMA` + `_ensure_schema` + `BEGIN IMMEDIATE` + 写入 + `commit()`（+ `close()`）；写事务跨越整段读-改-写，故**持锁时间 ≈ 连接 + DDL + 事务时间**。自 v2 起 `replace_checkpoint` 的重命名退避等待**不再**在锁内执行（见下一条），因此 v1 记录的「锁内 sleep」在传锁路径上已消除（observed）；v3 只把锁对象从裸 `RLock` 换成池化句柄，该结论不变。
- `replace_checkpoint` 与锁外退避（v2 引入，v3 行号更新）：签名 `replace_checkpoint(temporary, target, *, lock=None)`（`context_handlers/base.py:100-138`），`lock` 现标注为 `PooledLock | None`（104）。重试参数 `_REPLACE_ATTEMPTS = 5`、`_REPLACE_DELAY = 0.05`（71-72）。重命名失败时 137 调 `_backoff_outside_lock(lock, delay)`（`context_handlers/base.py:75-97`）：`delay <= 0` 直接返回（88-89）；`lock is None` 或本线程未持有 → `time.sleep(delay)`（90-92）；否则 `lock._release_save()`（93）→ `time.sleep`（95）→ `finally: lock._acquire_restore(state)`（97）；`delay *= 2` 于 138。文档 78-81 与 115-118 声明不变量：**只有退避等待在锁外，每次 `os.replace`（132）尝试仍在锁内**，读线程看不到半发布状态。
- 传锁与否的差异（observed，行号已更新）：三处调用都传 `lock=checkpoint_lock(target)`（target 均为指针文件路径）——`context_handlers/linear/handler.py:1070`、`context_handlers/linear/handler.py:1295`、`graph_memory/graph_store.py:550`。`save` 路径（1020 → `_save_locked` 1023-1085）持有该指针锁 → `_is_owned()` 为真 → 释放后等待；`activate_edit`（1304-1316）→ `_save_durable`（1252）到 1295 时**不**持指针锁（`store.save_context` 的 `_write_transaction` 已在 259/382 释放）→ `_is_owned()` 为假 → 在无锁状态下 `time.sleep`（同样不是锁内 sleep）。两种传法在池化后都成立：`graph_memory/handler.py:533` 创建句柄后一路传同一个对象（531-535 → 545 → `graph_memory/graph_store.py:550`），而 1070/1295 是**新借的同键句柄**——池把同一个键解析到同一条目，`_is_owned()` 走 `current_lock()`（`lock_pool.py:273-290`）判的是底层 `RLock` 的线程持有者，与句柄身份无关（observed 代码结构）。
- 遗留风险（observed 结构 / unresolved 后果）：退避路径依赖代理方法 `_is_owned`/`_release_save`/`_acquire_restore`（`lock_pool.py:288-290,292-309,311-331`；`PooledLock` 自述 27-31）。两点后果：(a) 传入对象若既不是 `PooledLock` 也不是 `RLock`，90 的 `lock._is_owned()` 抛 `AttributeError`；(b) 句柄绑定自己的 key——「持 A 键的锁、传 B 键的句柄」时 `_is_owned()` 必为假，退避会在仍持有 A 键互斥锁时 `time.sleep`；池化让这种误传更易发生（任何一次 `checkpoint_lock(别的路径)` 都是新句柄）。当前三个调用点都不属于 (a)(b)（observed），属潜在陷阱。
- 退避窗口的语义（inferred，v3 补充淘汰面）：释放窗口内其它线程可以完成整次写事务（含 `os.replace`），因此「两次重命名尝试之间」不再互斥；最终发布仍以最后一次成功的 `os.replace` 为准，v1 的「重试全程独占」表述已不成立。窗口内条目不会被淘汰：原句柄仍持 pin，`_release_save` 又自己补一次 pin（`lock_pool.py:302-309`），`_acquire_restore` 在 `finally` 里 unpin（319）→ 恢复的一定是同一把互斥锁（observed 代码结构）。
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
| `llmfetcher.context.checkpoint` | release → wait → reacquire（自边，同键） | 自身 | `replace_checkpoint` 遇 `PermissionError` 的退避：93 释放 → 95 `time.sleep` → 97 重取；窗口内其它线程可完成整次写事务；窗口内 pin 由 `_release_save`/`_acquire_restore` 维持（`lock_pool.py:302-331`） | `context_handlers/base.py:75-97,129-138` | observed |
| （无反向边） | — | — | 只读路径不取 `checkpoint_lock`（`storage.py` 的 `read_*` 直连 `mode=ro`）→ 读不阻塞写（WAL，注释 485） | `context_handlers/storage.py:401,485-486` | observed |
| `llmfetcher.context.checkpoint` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池、同线程；守卫是 `RLock`（`lock_pool.py:110`）。`release()` 后 `_unpin` 取守卫（349-351）；同键重入时 `_pin`（235）也在仍持有该键互斥锁时取守卫；`_is_owned`/`_release_save` 经 `_resolve`/`_pin`（286、302）同理。反向未见（守卫内不取任何池化互斥锁）→ 跨边界权威记录在 [../LOCK_RELATION.md](../LOCK_RELATION.md) | `lock_pool.py:147-159,161-170,172-182,341-351`；`context_handlers/base.py:68` | observed |
| `llmfetcher.context.retrievedIndex` | acquire-while-held（释放/重入路径） | `llmfetcher.lockPool.guard` | 同池、同线程；**另一池**的守卫（`context_handlers.index_locks`），机制同上，反向未见 | `lock_pool.py:147-170,341-351`；`context_handlers/retrieved.py:76` | observed |

## 风险 / 覆盖

- （已收口）键归一化：所有写者统一经 `checkpoint_lock_key`（`context_handlers/base.py:34-49`）→ `resolve()`，v1 的「同一数据库不同写法拿到两把锁」风险由函数化归一化处理（observed，调用点逐个核对）；指针键与数据库键仍是两把锁，由固定获取顺序覆盖。
- 检查点锁池（`_CHECKPOINT_LOCKS`，`context_handlers/base.py:31`）与索引锁池（`_INDEX_LOCKS`，`context_handlers/retrieved.py:62`）**已改为有界池**（v3）：`_prune`（`lock_pool.py:184-199`）在 `len(entries) > limit` 时按最近最少使用淘汰 `pins == 0` 的条目；v2 记录的「无淘汰、每个新路径新增一项」结论**作废**。仍成立的两条边界：(a) 上限默认 256（`lock_pool.py:52`，可用 `LLMFETCHER_LOCK_POOL_LIMIT` 覆盖，55；每池在模块导入时各读一次，`lock_pool.py:107`），(b) 上限**不是硬上界**——找不到空闲候选时 `_prune` 直接返回（196-197），全部条目都在用或等待中时池会超过上限（observed 结构）。条目数、真实淘汰频次未测（inferred 边界，未做运行时采样）。
- 写事务持锁期间包含连接建立、PRAGMA/DDL 与 Python 侧序列化（observed）。
- `_backoff_outside_lock` 依赖 `PooledLock` 代理的 `_is_owned`/`_release_save`/`_acquire_restore`（`context_handlers/base.py:90,93,97`；代理实现 `lock_pool.py:288-331`）；非 `PooledLock`/`RLock` 或「持 A 传 B」时行为退化 → unresolved（见上）。
- （v2 已记）`save_context` 每次进入都先调 `self.initialize()`（`context_handlers/durable.py:333`）→ **每次保存**都多一次 `checkpoint_lock` 取放（267-275）与一次 `sqlite_master` 查询（268）；属可优化点（observed）。
- （仍在）`activate_edit`（`context_handlers/linear/handler.py:1304-1316`）不取指针锁：指针文件的 `os.replace`（1295）在该路径上没有指针锁保护（observed 结构 / inferred 后果）。
- 仍未做：运行时实例数、持锁时长、跨进程竞争实测。

## 临界区与锁粒度

- 本轮（v3 同步）对象：`context_handlers/base.py`、`context_handlers/retrieved.py`、`graph_memory/graph_store.py`、`llmfetcher/lock_pool.py`；为把 `llmfetcher.context.checkpoint` 与 `llmfetcher.context.retrievedIndex` 的获取点列全，另核对了 `context_handlers/durable.py`、`context_handlers/storage.py`、`context_handlers/linear/handler.py`、`context_handlers/linear/paging.py`、`graph_memory/handler.py`（本轮未改动，只复核行号）。
- 方法：静态阅读 + 按缩进计算的块范围（未运行代码、未做线程转储）。跨度写作「起始行-块末行」；`with a, b:` 的块从该行算到缩进退出的最后一行。
- **不作运行时结论**：不给出实例数、持锁时长或吞吐，也不声称无死锁。
- 「粒度评估」三档：紧凑 / 偏大（含 CPU 重活或 O(n) 拷贝）/ 含阻塞风险（锁内有 I/O、等待或 sleep）。

| Lock ID | 受保护状态 | 获取点 | 临界区跨度 | 锁内 I/O 或阻塞 | 粒度评估 | 证据 |
|---|---|---|---|---|---|---|
| `llmfetcher.context.checkpoint` | 同一路径的写事务串行（键 = 解析后路径，`context_handlers/base.py:49`；池 `_CHECKPOINT_LOCKS` 31）+ 读写互斥（分页读与指针写共用同一把锁） | `context_handlers/base.py:68`（`borrow`，不取锁；池守卫在 `lock_pool.py:148-159`，块内只有 dict 操作）；业务获取点：`context_handlers/durable.py` 253, 267、`context_handlers/storage.py` 482, 593、`context_handlers/linear/handler.py` 1020, 1105、`context_handlers/linear/paging.py` 47, 87、`graph_memory/handler.py` 534 | `lock_pool.py` 148-159（pin）、162-170（unpin）；`context_handlers/durable.py` 253-259（真实跨度 = 调用方块：334-382、386-390、394-399、402-407、410-420、424-425、429-432）、267-275；`context_handlers/storage.py` 482-524、593-619；`context_handlers/linear/handler.py` 1020-1021（真实跨度 = `_save_locked` 1023-1085）、1105-1110；`context_handlers/linear/paging.py` 47-60、87-99；`graph_memory/handler.py` 534-535（真实跨度 = `_save_locked` 537-566） | **有**：`mkdir`+`sqlite3.connect`（`context_handlers/storage.py:403-404`；`context_handlers/durable.py:229-231`）、`PRAGMA journal_mode/synchronous/busy_timeout`（`context_handlers/storage.py:486,489-491,596-599`；`context_handlers/durable.py:234-236,273-274`）、`_ensure_schema`（492,600）、`BEGIN IMMEDIATE`（496,602,254，可等 busy timeout）、`commit()`（519,614,259）、`executescript(CONTEXT_SCHEMA)`（275，脚本自带 `BEGIN IMMEDIATE`，见 `context_handlers/durable.py:24`）、`fsync`（`context_handlers/linear/handler.py:1069,1294`、`graph_memory/graph_store.py:549`）、`os.replace`（`context_handlers/base.py:132`，重试 129-138）。**退避 `time.sleep`（`context_handlers/base.py:91,95`）已在锁外** | **偏大 / 含阻塞风险**（持锁时间 ≈ 连接 + DDL + 事务 + fsync；已不含 sleep 等待） | observed |
| `llmfetcher.context.retrievedIndex` | 归档索引文件的读-改-写（`context_handlers/retrieved.py:785-806`） | 76（`borrow`，不取锁；池守卫 `lock_pool.py:148-159`）, 787 | `lock_pool.py` 148-159, 162-170；`context_handlers/retrieved.py` 787-806 | **有**：`exists`+`read_text`（788-789）、`mkdir`+`mkstemp`+`fsync`+`os.replace`（79-91，经 793/801/803 调用） | **偏大 / 含阻塞风险** | observed |
| `llmfetcher.context.sqlite` | 跨进程写串行（`BEGIN IMMEDIATE` + busy timeout），本仓库唯一跨进程机制 | `BEGIN IMMEDIATE` 于 `context_handlers/durable.py:254`（统一 `_write_transaction`，7 个写方法共用）与 `context_handlers/durable.py:275`（`initialize` 的 schema 脚本，脚本内 24）；`context_handlers/storage.py` 496, 602 | durable 侧 = 各写方块的 yield 区间 334-382、386-390、394-399、402-407、410-420、424-425、429-432；storage 侧 496-519（内层 try 497-522）与 602-614（内层 603-617） | **有**：`BEGIN IMMEDIATE` 本身即阻塞点，上限由 busy timeout 决定——例行写 5000 ms（`context_handlers/durable.py:19`；`context_handlers/storage.py:490,598`），`initialize`（267）与 `reconcile`（429）30000 ms（`context_handlers/durable.py:20`） | 不可避免（跨进程唯一串行点）；**进程内 `checkpoint_lock` 现覆盖 8/8 个 durable 写入口**（7 个经 `_write_transaction` + `initialize` 在 267 直接取锁）→ v1 的覆盖缺口已闭合 | observed（设置值）/ inferred（有效等待值） |

### `llmfetcher.context.checkpoint`

- 受保护状态 / 不变量：(a) 同一数据库/指针路径的写事务在进程内串行（键 `checkpoint_lock_key`，`context_handlers/base.py:49`，池 `_CHECKPOINT_LOCKS` 31；底层互斥体是每键 `RLock`，`lock_pool.py:85`）；(b) 乐观版本校验——`head.revision != expected_revision` 抛 `ContextConflictError`（`context_handlers/durable.py:343-344`），成功后 `revision+1`（373）；(c) 指针文件与图文件的「成对事务边界」（`graph_memory/handler.py` 542-544 注释，545-551 调用）；(d) 发布互斥——每次 `os.replace` 尝试都在锁内（`context_handlers/base.py:115-118` 注释）。
- 获取点与跨度（列全）：
  - `lock_pool.py` 148-159（`_pin`，池守卫，块内只有 `OrderedDict` 读写 + `_prune`）与 162-170（`_unpin`）；`context_handlers/base.py:68` 只做 `borrow`，不进任何临界区；`Path.resolve()` 在 49。
  - `context_handlers/durable.py` 253-259（`_write_transaction`：253 一行同时取锁与开写连接，254 `BEGIN IMMEDIATE`，256 `yield`，257-258 `except BaseException: rollback; raise`，259 `commit()`）。真实持锁区间 = 调用方块：`save_context` 334-382（本家族最长）、`begin_compaction` 386-390、`begin_attempt` 394-399、`finish_attempt` 402-407、`generated` 410-420、`terminate` 424-425、`reconcile` 429-432。
  - `context_handlers/durable.py` 267-275（`initialize`：不经 `_write_transaction`，注释 262-265 给出理由——它要设 `journal_mode=WAL` 再跑自带事务的 schema 脚本；仍取 `checkpoint_lock` 以免与写者竞争，使用 30000 ms 预算）。
  - `context_handlers/storage.py` 482-524（`append_rows`）、593-619（`replace_active`）。
  - `context_handlers/linear/handler.py` 1020-1021（`save`，块内单行 `return self._save_locked(...)`，真实跨度 = `_save_locked` 1023-1085）、1105-1110（`load` 读指针 / 切到 durable 存储）。
  - `context_handlers/linear/paging.py` 47-60、87-99（**分页读也取这把锁**，注释 45-46 给出理由：Windows 上读句柄会让 `os.replace` 报 access denied）。
  - `graph_memory/handler.py` 534-535（块内单行 `_save_locked`，真实跨度 = 537-566：图文件落盘 + 上下文落盘）。
- 锁内 I/O 或阻塞：**有，可分四层**。
  1. 连接与 DDL：`storage._connect`（483/594 → 403 `mkdir`、404 `connect(timeout=30)`）；`PRAGMA journal_mode=WAL`（486/596）、`PRAGMA busy_timeout=5000`（489-491/597-599）、`_ensure_schema`（492/600 → 407-436 的 `CREATE ... IF NOT EXISTS`）。durable 侧 `connection()` 在 229-231 开连接、234-236 设 `foreign_keys`/`busy_timeout`/`synchronous=FULL`；`initialize` 在 273-275 设 `journal_mode`/`synchronous` 并 `executescript(CONTEXT_SCHEMA)`（脚本自带 `BEGIN IMMEDIATE`，见 24）。
  2. 事务起点：`BEGIN IMMEDIATE`（496 / 602 / 254）——跨进程等写锁，等待上限受 busy timeout 约束（例行写 5000 ms、`initialize`/`reconcile` 30000 ms），**等待期间持有进程内互斥锁**（池化句柄所代理的 `RLock`，`lock_pool.py:85`；等待发生在池守卫之外，`lock_pool.py:235-237`）。
  3. Python 侧序列化：`save_context` 的 `json.loads`（352、355、361）与 `_json(handler_state)`（374）、`_json(plan)`/`_json(boundary)`（377）都在块内；storage 的 payload 由调用方在锁外序列化（`context_handlers/linear/handler.py:1275-1277`）。
  4. 提交与关闭：`commit()`（519 / 614 / 259）；durable 路径 236 设 `PRAGMA synchronous=FULL` → 提交会 fsync；`connection()` 的 `finally: close()`（238）在锁内（`with A, B:` 先退 B）；`save_context` 提交后仍在同一锁内 `return self._head(connection)`（380）。
  另有一处**锁外**等待：`replace_checkpoint`（`context_handlers/base.py:100-138`）在 `PermissionError` 时按 `_REPLACE_ATTEMPTS=5`、`_REPLACE_DELAY=0.05`（71-72）指数退避（138 `delay *= 2`），退避经 `_backoff_outside_lock`（75-97）在**释放该互斥锁之后** `time.sleep`（95）。释放窗口内条目仍被 pin（`lock_pool.py:302-331`）→ 不会被 `_prune` 淘汰。
- 异常与取消路径：storage 两个写方法用 `try/except Exception: rollback; raise`（520-522、615-617）+ `finally: close()`（523-524、618-619），`with checkpoint_lock` 保证任何异常（含 `BaseException`）都释放进程内锁；durable 统一在 `_write_transaction` 内 `except BaseException: rollback; raise`（257-258），`connection()` 的 `finally: close()`（238）保证连接关闭；`save_context` 的提前返回分支（342 与 `generated` 的 417）先 `rollback()` 再 `return`，锁随 `with` 释放。
- 嵌套获取：两种形态。
  - 同族不同键（指针路径 → 数据库路径）：`context_handlers/linear/handler.py` 1020 取 `checkpoint_lock(<指针>)` 后，legacy 分支 1030 → 1318 `_save_sqlite_rows` → `storage.append_rows`/`replace_active` 再取 `checkpoint_lock(<指针>.sqlite3)`（`context_handlers/storage.py:482,593`）；durable 分支 1025 → 1272 `store.save_context` → 334 `_write_transaction` 再取数据库键（`context_handlers/durable.py:253`）。顺序恒为「指针 → 数据库」，静态未见反向（observed）。
  - 同键重入：`graph_memory/handler.py` 534 取锁后 → 547-551 `self.linear.save(target)` → `context_handlers/linear/handler.py` 1020 再取同一键，靠 `RLock` 重入（observed）；`context_handlers/durable.py` 333 先 `initialize()`（267 取同键、275 释放）再 334 取同键，是同线程顺序取放（observed）。
  - 例外：`activate_edit`（`context_handlers/linear/handler.py:1304-1316`）直接调 `_save_durable`，**不**先取指针锁 → 1295 的指针 `replace_checkpoint` 在没有指针锁的情况下执行（observed）→ 指针文件替换并非在所有路径上都被指针锁保护（后果 inferred：并发 `save` 与 `activate_edit` 会对同一目标做 `os.replace`，退回首段 `context_handlers/base.py:129-138` 的重试路径）。
- 粒度评估：**偏大 / 含阻塞风险**——临界区含「连接建立 + PRAGMA/DDL + 事务 + commit(fsync) + close」，其中只有事务体是不变量真正需要的；自 v2 起唯一的显式等待（重命名退避 sleep）已在锁外（observed）。v3 的池化没有改变粒度，只改了锁对象的构造与淘汰策略（文件 I/O 全部仍在临界区内）。
- 建议（proposed）：
  1. 把连接建立与 PRAGMA/DDL 移到取锁之前（`context_handlers/storage.py` 483-495、594-601）：等价性——DDL 全是 `IF NOT EXISTS` 幂等语句，`journal_mode=WAL` 是库级持久属性；风险——两线程并发执行 `PRAGMA journal_mode=WAL` 时可能直接得到 `database is locked` 而不是等待，需实测（本轮未验证）。durable 侧 253 的 `with A, B:` 要拆成「锁内开连接」以外的结构，属同类改动、影响面更大。
  2. 为每个数据库路径缓存「schema 已就绪」标记，使 `_ensure_schema`（492/600）与**每次** `save_context` 里的 `initialize()`（333 → 267-275）不必重复执行；等价性——schema 静态；**风险**——`initialize` 还承担「已有库但版本不符就报错」的校验（270-272），短路会丢该校验，必须保留首次检查。
  3. `save_context` 374 的 `_json(handler_state)` 可由调用方预先序列化后传入；等价性——同一 dict 的 `json.dumps` 结果确定；风险——调用方必须传快照副本，否则锁外序列化可能读到被并发改写的 `handler_state`。
  4. **不要**把锁缩到 commit 之前：乐观版本校验（343-344、349-350、373）依赖「读-判-写-提交」在同一临界区内完成；中途释放后进程内并发写者只能靠 SQLite busy timeout 兜底。
  5. 分页读（`context_handlers/linear/paging.py` 47、87）理论上可只把 `read_text` 指针留在锁内、把读库移出；风险——会重新引入注释 45-46 描述的 Windows replace 冲突，**建议保持现状**。
  6. `_backoff_outside_lock` 建议对传入对象做校验（要求 `PooledLock` 实例；或改成显式断言该 key 的互斥锁已被本线程持有，例如 `lock.key == checkpoint_lock_key(target)` 且 `lock._is_owned()`），避免「持 A 传 B」时悄悄在持锁状态下 sleep（observed 潜在陷阱，见上；池化后新句柄随处可见，误传代价更低）。

### `llmfetcher.context.retrievedIndex`

- 受保护状态 / 不变量：归档索引文件（每归档目录一个 `INDEX.md`）的读-改-写；键为 `path.resolve()`（`context_handlers/retrieved.py:76`，池 `_INDEX_LOCKS` 62，句柄代理 `lock_pool.py:202`）。不变量：同一 `filename` 在索引里只保留一行（790-799 的替换分支），行格式见 786。
- 获取点与跨度（列全）：池守卫 `lock_pool.py:148-159`（块内只有 1 次条目查建与 `_prune`；`path.resolve()` 在 `context_handlers/retrieved.py:76` 的 `borrow` 参数里，不进任何临界区）；业务临界区只有 787-806（`_update_index`）。
- 锁内 I/O 或阻塞：**有**。788 `index_path.exists()`、789 `read_text`，以及 793/801/803 三处 `_write_text_atomic` → 81 `mkdir`、82 `mkstemp`、84-87 `fdopen`+`write`+`flush`+`os.fsync`、88 `os.replace`、89-91 `finally` 清理临时文件。
- 异常与取消路径：`with` 保障释放（`PooledLock.__enter__`/`__exit__`，`lock_pool.py:234-245`；`__enter__` 内 `acquire` 失败会先 `_unpin` 再上抛，238-240）；`_write_text_atomic` 的 `finally`（89-91）清理临时文件后异常继续上抛；800 的提前 `return` 也正常释放。
- 嵌套获取：块内不取别的业务锁（`_write_text_atomic` 不取锁）；唯一附带获取是句柄 `__enter__` 里的池守卫（`lock_pool.py:148-159`，叶子），方向为 `llmfetcher.context.retrievedIndex → llmfetcher.lockPool.guard`，见「本地边」。
- 粒度评估：**偏大 / 含阻塞风险**——整个 read-modify-write 加 `fsync` 都在锁内；`fsync` 是其中无法缩短的磁盘同步。
- 建议（proposed）：(a) 只锁「读旧文件 + 计算新文本」而把 `_write_text_atomic` 移出锁外会引入丢失更新（两次追加互相覆盖）→ **不可取**；(b) 可缩小的是 `fsync`：锁内写临时文件、锁外 `fsync`+`replace`，等价性——同一进程内不会有两个写者同时进入读-改-写段，风险——`replace` 顺序可能与锁内顺序不同，且 Windows 上并发 replace 同一目标仍会 access denied（同类说明见 `execution_graph/graph.py:125-128`），收益不确定；(c) 根治方案是让每个归档项写自己的文件、索引改为追加清单，属结构改动，不在本轮。**结论：保持现状，仅记录 `fsync` 在锁内。** 本轮该文件的锁相关改动只有池化（`_INDEX_LOCKS_GUARD` → `LockPool`），业务临界区行号已随文件增长整体平移（778-797 → 787-806），粒度结论不变（observed）。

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
  - v1 的「锁内 `time.sleep`」**已结算**：退避等待改由 `_backoff_outside_lock`（`context_handlers/base.py:75-97`）在锁外执行，三个调用点（`context_handlers/linear/handler.py:1070,1295`、`graph_memory/graph_store.py:550`）都传 `lock=checkpoint_lock(target)`；`activate_edit` 路径未持该锁，走无锁分支（observed）。
  - 仍未结算：运行时持锁时长与跨进程竞争频率（未测量）；`_backoff_outside_lock` 依赖 `PooledLock` 代理的 CPython `RLock` 私有 API（unresolved）；`activate_edit` 不取指针锁的结构性问题（v1 已记，本轮仍在，`context_handlers/linear/handler.py:1304-1316`）；「先 SQLite 写锁再取 checkpoint 锁」的调用方是否穷尽（unresolved）。v3 新增未结算：两个池的真实条目数/淘汰频次，以及「全部条目都在用时池超过上限」的实际影响（未做运行时采样）。
