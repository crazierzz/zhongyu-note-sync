# 状态管理流程说明

本文说明 `zhongyu-note-sync` 本地状态管理的存储结构、数据类型、函数调用关系以及一次 `run` 中状态如何变化。核心实现位于：

- `python_note_sync/state.py`：SQLite 状态库与状态迁移方法。
- `python_note_sync/runner.py`：同步流程、轮次准备/续做/投递。
- `python_note_sync/cli.py`：状态查看、SQL 维护、清理命令。
- `python_note_sync/db_tools.py`：只读查看与 SQL 执行封装。
- `python_note_sync/freshness.py`：静默期判定。
- `python_note_sync/stop_switch.py`：急停标记（与状态库同目录的独立 JSON 文件）。

---

## 1. 状态边界与文件位置

核心业务状态保存在一个 SQLite 数据库中，默认路径是：

```text
~/.zhongyu-note-sync/state.sqlite3
```

与状态库同目录的附属状态：

| 路径 | 作用 | 是否属于 `SyncState` |
|---|---|---|
| `state.sqlite3` | `sessions`、`pages` 两张表，保存源笔记绑定与每页轮次状态 | 是 |
| `conversation-media/` | 缓存的页面缩略图，按内容哈希存放 | 路径由 `SyncState` 管理，文件不在 SQLite 中 |
| `stop` | 急停标记 JSON，由 `stop_switch` 读写 | 否 |
| `task.json` | 默认定时任务配置（账号、目录、正则、配额、静默期） | 否 |
| `ai.json` | AI provider 与模型假名配置 | 否 |
| `secrets.json` | 凭据/密钥（文件后端时） | 否 |

`SyncState` 只按云笔记原生标识建键：

```text
account_key = 小写 API 域名 | user_id
source_file_id = 源笔记 fileId
page_index = 源笔记页面序号（从 0 开始）
```

因此本地状态不依赖标题、文件路径或云端顺序；改标题、移动目录、调整页面顺序不会误触发新轮次。

---

## 2. 核心数据类型

### 2.1 云端输入模型（`python_note_sync/models.py`）

```python
@dataclass(frozen=True)
class Note:
    file_id: str
    file_name: str
    type: int
    parent_id: str
    update_time: str
    raw: dict[str, Any]

@dataclass(frozen=True)
class NoteResource:
    page_index: int
    resource_type: int
    url: str
    raw: dict[str, Any]
```

- `Note` 由 `Note.from_api(dict)` 构造，`update_time` 取 `updateTime`，缺省回退 `updateTimeStamp`。
- `NoteResource` 表示源笔记某页的一条资源；`page_index` 用于把资源归并成页面。

### 2.2 页面清单类型（`python_note_sync/runner.py`）

```python
@dataclass(frozen=True)
class ManifestPage:
    page_index: int
    resources: tuple[NoteResource, ...]
```

`_manifest_pages(resources: list[NoteResource]) -> list[ManifestPage]` 按 `page_index` 分组并升序排列。只有资源中出现的页码才会进入清单；`_pending_pages()` 再与状态库中的已登记页码做差集，得到待处理页。

### 2.3 SQLite 中的会话与轮次

`sessions` 查询结果（`dict`，来自 `sqlite3.Row`）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `account_key` | `TEXT` | 账号键 `netloc|user_id` |
| `source_file_id` | `TEXT` | 源笔记 id |
| `target_folder_id` | `TEXT` | 首次处理时绑定的目标目录 id |
| `created_at` | `TEXT` | UTC ISO 时间 |
| `updated_at` | `TEXT` | UTC ISO 时间 |

`pages` 查询结果（`dict`）同时充当“页面状态”和“待处理轮次”记录：

| 字段 | 类型 | 含义 |
|---|---|---|
| `account_key` | `TEXT` | 账号键 |
| `source_file_id` | `TEXT` | 源笔记 id |
| `page_index` | `INTEGER` | 页码，从 0 开始 |
| `status` | `TEXT` | 只能是 `pending_ai` / `pending_upload` / `complete` |
| `model_ref` | `TEXT` | 使用的模型假名（alias），不是密钥 |
| `prompt_text` | `TEXT` | 本页最终提示词 |
| `image_path` | `TEXT` | 缓存缩略图路径，可为空 |
| `reply_text` | `TEXT` | AI 回复全文；续传渲染/上传依赖它 |
| `output_file_id` | `TEXT` | 输出笔记在云端的 fileId |
| `output_name` | `TEXT` | 输出笔记标题 |
| `error` | `TEXT` | 最近一次错误，写入时截断到 500 字符 |
| `created_at` | `TEXT` | 轮次创建时间（UTC ISO） |
| `updated_at` | `TEXT` | 最近更新时间（UTC ISO） |

`status` 的取值不是独立枚举类型，而是 SQLite `CHECK` 约束和字符串字面量：

```text
pending_ai      -> 已登记轮次，尚未拿到可用 AI 回复
pending_upload  -> AI 回复已保存，尚未完成渲染/上传
complete        -> 输出笔记已上传成功（或由 mark-seen 直接标记完成）
```

### 2.4 状态查看返回的数据结构

`SyncState.inspect_notes() -> list[dict]` 返回每条已登记源笔记的嵌套视图：

```python
{
    "accountKey": str,
    "sourceFileId": str,
    "targetFolderId": str,
    "createdAt": str,
    "pages": [
        {
            "pageIndex": int,
            "status": str,
            "modelRef": str | None,
            "outputName": str | None,
            "outputFileId": str | None,
            "error": str | None,
            "hasReply": bool,
            "hasImage": bool,
            "createdAt": str,
            "updatedAt": str,
        }
    ],
    "counts": {status: count},
}
```

`cli._status_report(path, account, note_id)` 在此基础上生成 `status` 命令报告：

```python
{
    "stateFile": str,
    "stateFileExists": bool,
    "timeZone": str,
    "noteCount": int,
    "pageCount": int,
    "unfinishedCount": int,   # status in ("pending_ai", "pending_upload")
    "notes": [...],
}
```

### 2.5 静默期与任务配置类型

`python_note_sync/task_config.py` 中的 `TaskConfig` 是冻结 dataclass：

```python
@dataclass(frozen=True)
class TaskConfig:
    school: str
    username: str
    source: str
    target: str
    pattern: str = ".*"
    max_pages: int = 10
    settle_seconds: int = DEFAULT_SETTLE_SECONDS  # 当前默认 60
```

`freshness.py` 的时间类型：

```python
parse_server_time(value: object) -> datetime | None
latest_note_activity(note: Note, resources: list[NoteResource]) -> tuple[datetime | None, str]
is_still_settling(latest: datetime | None, now: datetime, settle_seconds: int) -> bool
```

`latest_note_activity()` 会汇总笔记 `update_time` 及资源原始字段里的 `updateTimeStamp` / `createTimeStamp`，取最新时间；不把 `expirationTimeStamp` 当作修改时间。无法解析时间戳时返回 `(None, "")`，此时静默期检查被跳过。

---

## 3. SQLite 结构与不变量

### 3.1 Schema 版本

```python
SCHEMA_VERSION = 2
_LEGACY_TABLES = ("page_events", "turns", "pages", "sessions")
```

建表 SQL（`state.py::_SCHEMA`）：

```sql
CREATE TABLE IF NOT EXISTS sessions (
    account_key TEXT NOT NULL,
    source_file_id TEXT NOT NULL,
    target_folder_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_key, source_file_id)
);

CREATE TABLE IF NOT EXISTS pages (
    account_key TEXT NOT NULL,
    source_file_id TEXT NOT NULL,
    page_index INTEGER NOT NULL,
    status TEXT NOT NULL
        CHECK(status IN ('pending_ai','pending_upload','complete')),
    model_ref TEXT,
    prompt_text TEXT,
    image_path TEXT,
    reply_text TEXT,
    output_file_id TEXT,
    output_name TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_key, source_file_id, page_index)
);
```

关键不变量：

1. **`sessions` 一行代表“这篇源笔记已建立对话会话并绑定目标目录”**。主键是 `(account_key, source_file_id)`，`target_folder_id` 在首次处理时写入，之后不会静默改写。
2. **`pages` 一行代表“这一页已被登记处理过”**。没有行 = 从未处理；有行后即使失败也不会消失，因此下一轮可续做。
3. **`pages.status` 是三态状态机**，状态迁移只能沿规定方向完成；`error` 只是附加诊断，不代表另一个状态。
4. 两表之间没有外键；删除会话/源笔记时必须显式同时删除 `pages` 与 `sessions`（`_delete_pairs`、`clear_all` 已处理）。
5. 所有写入路径都经过 `self.connection` 的事务上下文（`with self.connection:`），时间戳由 `_now()` 生成 UTC ISO 字符串。
6. 状态库是 WAL 模式（`PRAGMA journal_mode=WAL`），并启用 `PRAGMA foreign_keys=ON`。

### 3.2 构造与 schema 重建

`SyncState.__init__(path: Path, read_only: bool = False)`：

- 可写模式：
  - 创建父目录与 `conversation-media/`；
  - `sqlite3.connect(path, timeout=30)`，`row_factory = sqlite3.Row`；
  - 执行 `_rebuild_stale_schema()`，再执行 `_SCHEMA`，写入 `PRAGMA user_version=2`；
  - 缓存当前表名到 `self.tables`。
- 只读模式：
  - 数据库文件存在时以 `mode=ro` URI 打开；
  - 文件不存在时使用 `:memory:`（等价于“尚无状态”）；
  - 若现有库 `user_version != 2`，只读检查不会升级数据库，而是回退到 `:memory:` 并打警告，下一次可写 `run` 才重建。
- `_schema_version() -> int` 读取 `PRAGMA user_version`。
- `_rebuild_stale_schema()`：当版本不等于 `SCHEMA_VERSION` 时，遍历 `_LEGACY_TABLES`，存在的旧表直接 `DROP TABLE` 并记录警告；不会迁移旧数据。

---

## 4. `SyncState` 函数清单与数据读写

| 函数 | 作用 | 读/写表 |
|---|---|---|
| `get_session(account, source_id) -> dict \| None` | 查询源笔记会话及目标绑定 | `sessions` |
| `create_session(account, source_id, target_id) -> None` | `INSERT OR IGNORE` 建立会话；已存在时不覆盖目标绑定 | `sessions` |
| `mark_pages_seen(account, source_id, page_indexes) -> int` | 把若干页直接写成 `complete`，不生成提示词/回复/图片 | `pages` |
| `known_page_indices(account, source_id) -> set[int]` | 返回该源笔记所有已登记页码 | `pages` |
| `last_model_ref(account, source_id) -> str` | 取 `page_index` 最大的非空 `model_ref`，用于未指定 `!model` 时沿用上次假名 | `pages` |
| `inspect_notes() -> list[dict]` | 汇总会话与页面，按 `created_at, rowid` 输出 | `sessions` + `pages` |
| `save_image(account, source_id, page_index, content, suffix) -> Path` | 按内容 SHA-256 缓存缩略图到 `conversation-media/<scope>/<digest[:2]>/<digest><suffix>` | 文件系统 |
| `create_turn(...) -> dict` | 插入 `pending_ai` 页面行，并校验同页已有轮次的模型/提示词一致性 | `pages` |
| `get_turn(account, source_id, page_index) -> dict \| None` | 查询单页状态 | `pages` |
| `unfinished_turns(account, source_id) -> list[dict]` | 查询 `status IN ('pending_ai','pending_upload')`，按 `created_at, rowid` 排序 | `pages` |
| `store_reply(account, source_id, page_index, reply) -> None` | 仅从 `pending_ai` 更新为 `pending_upload`，保存 `reply_text` 并清空 `error` | `pages` |
| `set_turn_error(account, source_id, page_index, error) -> None` | 写入 `error[:500]` 与 `updated_at`，**不改变 `status`** | `pages` |
| `mark_turn_complete(account, source_id, page_index) -> None` | 仅从 `pending_upload` 更新为 `complete`，清空 `error` | `pages` |
| `conversation_history(account, source_id, before_created_at) -> list[dict]` | 取同笔记、`status IN ('pending_upload','complete')`、`created_at` 早于当前轮次且有回复的记录，按 `created_at, rowid` 返回 `prompt_text/reply_text/image_path` | `pages` |
| `replace_output_file_id(account, source_id, page_index, output_file_id) -> None` | 更换输出笔记 id，用于主键冲突/续做重建 | `pages` |
| `clear_all(purge_media=False, dry_run=False) -> dict` | 清空两表，可选删除缓存图片 | `sessions` + `pages` |
| `remove_source(needle, purge_media=False, dry_run=False) -> dict` | 按 `source_file_id` 子串删除某源笔记全部状态 | `sessions` + `pages` |
| `remove_target(needle, purge_media=False, dry_run=False) -> dict` | 按 `target_folder_id` 子串删除所有绑定到该目标的源笔记状态 | `sessions` + `pages` |
| `close() -> None` | 关闭 SQLite 连接 | — |

### 4.1 `create_turn` 的幂等语义

```python
INSERT OR IGNORE INTO pages
(account_key, source_file_id, page_index, status, model_ref,
 prompt_text, image_path, output_file_id, output_name,
 created_at, updated_at)
VALUES (?, ?, ?, 'pending_ai', ?, ?, ?, ?, ?, ?, ?)
```

插入后重新 `get_turn()`：

- 行存在且 `model_ref`、`prompt_text` 都一致：返回已有行；
- 行存在但这两项不一致：抛出 `CloudNotesError("该页面已有待处理轮次，内容或模型不一致；请先检查本地会话状态")`；
- 未查到行：抛出 `CloudNotesError("无法保存待处理对话轮次")`。

### 4.2 状态迁移的条件更新

- `store_reply` 的 SQL 带 `AND status='pending_ai'`；如果调用时状态不对，更新 0 行。`runner._complete_turn` 随后重新 `get_turn()` 并检查是否变成 `pending_upload`，否则报错。
- `mark_turn_complete` 带 `AND status='pending_upload'`；正常上传成功后由 `_deliver_turn` 调用。
- `set_turn_error` 不限制状态；因此 `pending_ai` 或 `pending_upload` 失败后仍保留原状态，下一轮会继续尝试。

### 4.3 会话历史与页面顺序

`conversation_history(account, source_id, before_created_at)` 的查询条件：

```sql
WHERE account_key=? AND source_file_id=?
  AND status IN ('pending_upload','complete')
  AND created_at < ?
  AND reply_text IS NOT NULL
ORDER BY created_at, rowid
```

因此：

- 只有已经拿到回复的轮次会进入上下文；
- `pending_ai`（尚未生成回复）不会出现在历史中；
- 上一轮 `pending_upload`（已回复但尚未上传完）仍会进入后续轮次的历史；
- 同页重试续做时，用该轮自己的 `created_at` 作为上界，避免把自己或后续页当作历史。

---

## 5. 状态机

```text
                         mark_pages_seen
                ┌──────────────────────────────┐
                │                              ▼
 无 pages 行 ──create_turn──► pending_ai ──store_reply──► pending_upload ──mark_turn_complete──► complete
（未处理）                     │                              │
                              │ set_turn_error               │ set_turn_error
                              ▼                              ▼
                         仍为 pending_ai               仍为 pending_upload
                         （error 非空）                （error 非空）
```

说明：

- 失败不会回退或删除行；`error` 记录诊断，原状态保留，下一轮优先续做。
- `complete` 页面不会再次上传；只有手动把它改回 `pending_upload`（或删除 `pages` 行）才会重新投递/重新分析。
- `mark-seen` 是一种捷径：直接把未见过的页写成 `complete`，没有 `pending_ai` / `pending_upload` 中间态。

---

## 6. 一次 `run` 的状态管理流程

入口在 `cli.main()`（`python_note_sync/cli.py:779`），核心循环在 `runner.run_sync()`（`python_note_sync/runner.py:774`）。

### 6.1 运行前：急停与状态库打开

1. `cli.main()` 解析任务参数（显式参数或 `task.json` + `with_run_overrides()`）。
2. 未使用 `--no-stop-check` 时，在登录联网前调用 `stop_switch.preflight(args.state, resume=args.resume)`：
   - 本地存在 `stop` 标记且不是 `--resume`：返回 `locked`，本轮不发送任何网络请求；
   - `--resume`：调用 `clear_flag()` 删除标记后继续。
3. 登录后调用 `stop_switch.decide(...)` 检查云端 `stop` 笔记：
   - 命中且此前无标记：`write_flag()` 写 JSON 标记，返回 `stopped`；
   - 已有标记：返回 `paused`；
   - 未命中：允许运行。
4. 开始正式同步时创建 `state = SyncState(args.state)`（可写），并把 `stop_check` 回调传给 `run_sync()`；每条源笔记开工前会再检查一次，发现 `paused/stopped` 抛出 `StopRequested`，已完成部分的 SQLite 事务已经提交，下一轮可续做。

### 6.2 `run_sync()` 主流程

函数签名：

```python
def run_sync(
    client: CloudNotesClient,
    source_path: str,
    target_path: str,
    pattern: str,
    registry: AIProviderRegistry,
    state: SyncState,
    *,
    max_pages: int = 10,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
    trace: TraceFn | None = None,
    stop_check: Callable[[], tuple[str, str]] | None = None,
) -> tuple[int, int]
```

状态相关步骤如下：

#### 1. 解析目录、匹配源笔记

- `client.resolve_folder()` 解析源/目标目录 id，要求二者不同。
- `_matched_notes(client, source_id, pattern)` 列出并正则筛选源笔记。
- 初始化 `succeeded = failed = 0`、`budget = 0 if max_pages <= 0 else max_pages`。

#### 2. 每篇源笔记：资源、静默期

- 检查急停回调；配额用完则设置 `quota_exhausted` 并跳出。
- `resources = client.get_resources(note.file_id)`。
- `now = service_now()`；
- `latest, latest_source = latest_note_activity(note, resources)`；
- `fresh = is_still_settling(latest, now, settle_seconds)`。

静默期分支：

- **`settle_seconds > 0` 且 `latest is None`**：输出“源笔记没有可用时间戳，跳过静默期检查”，继续按未修改处理。
- **`state.get_session(account, note.file_id) is None` 且 `fresh`**：
  - 首次见到且仍在静默期：只输出 trace 日志，`continue`；
  - 不调用 `_pending_pages()`，不建 `sessions`，不写 `pages`，不占配额，不调用 AI。
- **已有会话且 `fresh`**：
  - 仍调用 `_pending_pages()`，但把新页延后：`deferred_count = len(pending_pages)`，随后 `pending_pages = []`；
  - 已存在的未完成轮次仍会处理；延后页不登记，下一轮重新按无行处理。

#### 3. `_pending_pages()`：计算新页与目标绑定

```python
def _pending_pages(
    client, state, note, target_id, resources, trace=None
) -> tuple[list[ManifestPage], str]
```

- 调用 `pages = _manifest_pages(resources)`。
- `session = state.get_session(account, note.file_id)`：
  - 无会话：输出“首次见到该源笔记”，调用 `state.create_session(account, note.file_id, target_id)`，`known = set()`，`bound_target = target_id`；
  - 有会话：`bound_target = session["target_folder_id"]`，`known = state.known_page_indices(account, note.file_id)`。
- `pending = [page for page in pages if page.page_index not in known]`。
- 返回 `(pending, bound_target)`。

注意：`known_page_indices()` 返回所有 `pages` 行（不论状态），所以 `complete`、`pending_ai`、`pending_upload` 都不会被当作“新页”。

#### 4. 未完成轮次与目标绑定冲突

- `unfinished = state.unfinished_turns(account, note.file_id)`，按 `created_at, rowid` 升序。
- `action = target_change_action(bound_target=bound_target, requested_target=target_id, has_work=bool(pending_pages or unfinished))`。

`target_change_action()`（`runner.py:761`）返回：

| 返回值 | 条件 | 本轮行为 |
|---|---|---|
| `"ok"` | 目标一致 | 正常处理 |
| `"skip"` | 目标不一致但 `has_work=False` | 输出提示后 `continue`，不改绑定/历史 |
| `"conflict"` | 目标不一致且存在新页或未完成轮次 | 抛出 `CloudNotesError`，要求使用原目标或 `status --remove-source <id>` 清状态 |

#### 5. 先续做未完成轮次

对 `unfinished` 中每个轮次按顺序调用：

```python
_complete_turn(client, state, registry, target_id, turn, trace, rebuild=True)
```

- `rebuild=True` 时 `_deliver_turn()` 先调用 `state.replace_output_file_id(..., generate_custom_file_id("h"))` 生成新输出 id，避免 `Notes/AddOrUpdate` 主键冲突。
- `_complete_turn()` 根据状态分支：
  - `pending_ai`：
    1. `conversation_history(account, source_id, turn["created_at"])` 取历史；
    2. `request_completion()` 调模型；
    3. `truncated_reply_error()` 检查截断；
    4. `state.store_reply(...)` 写入回复并转为 `pending_upload`；
    5. `state.get_turn(...)` 确认状态确实是 `pending_upload`。
  - `pending_upload`：
    1. `_deliver_turn()` 渲染回复为页面、上传到云端；
    2. 成功时 `state.mark_turn_complete(...)` 转为 `complete`；
    3. 上传主键冲突时 `replace_output_file_id()` 后重投一次。
- 任一轮续做失败：
  - `state.set_turn_error(account, note.file_id, page_index, _error_text(exc))`；
  - `failed += 1`，`note_failed = True`，`break`；
  - 因为 `status` 未变，下一轮仍会先续做它。
- 续做期间 `succeeded += 1`；若 `note_failed`，跳过该笔记的新页循环。

续做优先于新页，目的是保证同一笔记的对话顺序不被新页插队，且失败重试不会重复调用模型。

#### 6. 再处理新页

对 `pending_pages` 中每页按顺序：

1. 检查 `budget`（`max_pages=0` 表示不限）；配额不足则标记 `quota_exhausted` 并 `break`。
2. `turn = _prepare_new_turn(client, state, registry, note, target_id, page, trace, name_suffix=...)`：
   - `state.get_session()` 确认会话存在且 `target_folder_id == target_id`，否则报错；
   - `state.last_model_ref()` 取上次假名；
   - `_extract_page_text()` 抽取页面文本；
   - `parse_page_commands()` 解析 `!image`、`!model` 等指令；
   - `decide_page_input()` 决定是否附图及提示词；
   - 需要附图时校验并 `client.download_resource()` 缩略图，再 `state.save_image()` 缓存；
   - 生成 `output_id` 与 `output_name`；
   - `state.create_turn(...)` 插入 `pending_ai` 行并返回该行。
3. 如果非不限配额，`budget -= 1`（在 `_prepare_new_turn` 成功后扣减，即使后续 `_complete_turn` 失败也已占用本轮配额）。
4. `_complete_turn(client, state, registry, target_id, turn, trace)`（`rebuild=False`）：
   - `pending_ai` → 调模型 → `store_reply` 转 `pending_upload`；
   - `pending_upload` → `_deliver_turn` → `mark_turn_complete` 转 `complete`。
5. 成功 `succeeded += 1`；失败：
   - 若 `turn is not None`（已 `create_turn`），调用 `state.set_turn_error(...)`，状态保留；
   - 若 `_prepare_new_turn` 在 `create_turn` 之前失败（例如文本抽取、缩略图校验、模型配置错误），`turn` 仍为 `None`，不会留下任何 `pages` 行；
   - `failed += 1`，`break` 当前笔记的新页循环。

#### 7. 本轮结束

- `run_sync()` 返回 `(succeeded, failed)`；
- `cli` 打印“本轮完成：已上传 N 轮，失败 M”，存在失败时退出码 1；
- `finally: state.close()` 关闭连接。

### 6.3 一次新页的完整函数链

```text
run_sync()
  └─ _pending_pages()
       ├─ SyncState.get_session()
       ├─ SyncState.create_session()        # 首次见到该源笔记
       └─ SyncState.known_page_indices()
  └─ SyncState.unfinished_turns()           # 先续做，返回空时进入新页
  └─ _prepare_new_turn()
       ├─ SyncState.get_session()
       ├─ SyncState.last_model_ref()
       ├─ state.save_image()
       └─ SyncState.create_turn()          # 插入 pending_ai
  └─ _complete_turn()
       ├─ SyncState.conversation_history()
       ├─ SyncState.store_reply()          # pending_ai -> pending_upload
       ├─ SyncState.get_turn()
       ├─ _deliver_turn()
       │    ├─ _upload_bundle()
       │    │    └─ SyncState.replace_output_file_id()  # 主键冲突/重建
       │    └─ SyncState.mark_turn_complete()            # -> complete
       └─ (任一步失败) SyncState.set_turn_error()
```

---

## 7. `mark-seen`：跳过历史页

入口 `runner.mark_pages_seen()`（`runner.py:991`），由 `cli` 的 `mark-seen` 子命令调用。

流程：

1. 解析 `source_path`（以及可选 `target_path`），匹配源笔记；
2. 对每篇源笔记：
   - `state.get_session()` 读取既有绑定；
   - 无会话时，必须有 `--target`，否则报错；非 `dry_run` 调用 `state.create_session()`；
   - 有会话且传入的 `--target` 与绑定不一致时报错；
   - `pages = _manifest_pages(client.get_resources(note.file_id))`；
   - `known = state.known_page_indices()`；
   - `to_mark = [index for index in indexes if index not in known]`；
   - 非 `dry_run` 时调用 `state.mark_pages_seen(account, file_id, to_mark)`，以 `INSERT OR IGNORE` 写入 `complete` 行；
3. 返回 `report` 字典，包含 `mode`、`stateFile`、`noteCount`、`markedPageCount`、`notes`（每篇的 `fileId/fileName/pageIndexes/alreadySeen/markedPageIndexes`）。

`--dry-run` 模式下 `cli` 用 `SyncState(args.state, read_only=True)` 打开状态库，不写任何行。

---

## 8. 查看、SQL 与清理流程

### 8.1 `status` 只读查看

`cli._handle_status()` 处理 `status` 子命令：

- 普通视图：`_status_report(path, account, note_id)` → `SyncState(path, read_only=True)` → `inspect_notes()` → `_format_status()` 或 JSON。只读且不联网，不创建不存在的数据库文件。
- 时间字段：`db_tools.local_iso()` 把数据库中的 UTC ISO 时间转换成当前本地时区显示；SQL 结果中列名以 `_at` 结尾的字符串也会转换。
- `--tables`：`db_tools.describe_database(path, row_limit=args.rows)` 只读打开数据库，输出 `PRAGMA user_version`、`journal_mode`、每张表 DDL、列信息、行数、前 N 行。
- `--sql`：`db_tools.run_sql(path, sql, allow_write=args.allow_write)`：
  - 默认 `mode=ro` 只读打开；
  - `split_statements()` 按 SQLite 完整语句切分多条 SQL；
  - 每条语句返回 `sql/ok/columns/rowCount/changes/rows/truncated/maxRows`；
  - 默认最多返回 `MAX_SQL_ROWS = 200` 行，单元格按宽度截断；
  - 只有显式 `--allow-write` 才会用可写连接并真正提交修改。

### 8.2 清理与维护

`cli._run_status_maintenance()`（`cli.py:948`）处理 `status --clear / --remove-source / --remove-target`：

- 不创建不存在状态库；
- `--clear` 需要 `--yes` 或 `--dry-run`，否则退出码 2；
- 打开可写 `SyncState(path)`，调用：
  - `clear_all(purge_media=..., dry_run=...)`
  - `remove_source(needle, purge_media=..., dry_run=...)`
  - `remove_target(needle, purge_media=..., dry_run=...)`
- 匹配规则：`_matching_sources()` / `_matching_targets()` 用 `instr(lower(...), lower(?)) > 0` 做子串匹配，不使用 LIKE 通配符；
- `dry_run=True` 时只统计并返回 `{sessions, pages, media, sources, applied: False}`，不修改；
- 实际删除时同时删除 `pages` 与 `sessions`，并通过 `_collect_media()` 收集 `image_path` 且只删除确实位于 `self.media_dir` 下的文件；
- 返回结果包含 `stateFile`、`action`、`sessions`、`pages`、`media`、`sources`（`remove_target` 还包含 `targets`）。

> 重新投递已成功页面：可用 `status --allow-write --sql` 把某页 `status` 从 `complete` 改为 `pending_upload`（保留 `reply_text`），再运行 `run`。此时 `_deliver_turn(rebuild=True)` 会换新输出 id 重新渲染上传，不再调用模型。

---

## 9. 急停标记与其他配置状态

### 9.1 急停标记（`stop_switch.py`）

状态库同目录下的 `stop` 文件是独立 JSON 标记，不进入 SQLite：

```python
{
    "triggeredAt": "YYYY-MM-DD HH:MM:SS",
    "noteId": "...",
    "noteName": "stop",
    "where": "c/stop",
    "reason": "云端存在 stop 笔记",
}
```

相关函数：

| 函数 | 行为 |
|---|---|
| `flag_path(state_path) -> Path` | 返回 `state_path.parent / "stop"` |
| `read_flag(state_path) -> dict \| None` | 读取标记；损坏时返回最小默认字典 |
| `write_flag(state_path, note=..., where=...) -> Path` | 写入 JSON 并尽量 `chmod 600` |
| `clear_flag(state_path) -> bool` | 删除标记，返回是否真的删除 |
| `find_stop_note(notes, stop_name) -> Note \| None` | 忽略大小写/首尾空白匹配名字 |
| `preflight(state_path, resume=False, ignore=False)` | 不联网的启动检查；`locked` 时阻止网络请求，`resume` 时清标记 |
| `detect(client, stop_path, stop_name)` | 云端定位目录并查找 stop 笔记 |
| `decide(client, state_path, ...)` | 综合本地标记与云端状态返回 `run/resumed/paused/stopped`，按需写标记 |

急停只影响是否继续发请求；它不会修改 `state.sqlite3` 中已提交的轮次。

### 9.2 任务配置与静默期

- `task_config.py`：
  - `TaskConfig` 含 `max_pages`、`settle_seconds`（当前默认 60 秒）。
  - `validate_task(data)` 校验必填字段、正则、`max_pages >= 0`、`settle_seconds >= 0`。
  - `save_task()` 用临时文件 + `fsync` + `os.replace` 原子写入 `~/.zhongyu-note-sync/task.json`，权限 600。
  - `with_run_overrides(config, max_pages=..., settle_seconds=...)` 用 `dataclasses.replace` 生成本轮覆盖配置。
- `freshness.py`：
  - `parse_server_time()` 支持 `YYYY-MM-DD HH:MM:SS`、ISO8601、Unix 秒/毫秒时间戳；无时区按北京时间解释；`0`/无法解析返回 `None`。
  - `is_still_settling()`：`settle_seconds <= 0` 或 `latest is None` 返回 `False`；否则比较 `now - latest < settle_seconds`（未来时间视为刚修改）。
- 在 `run_sync()` 中，静默期只改变“本轮是否处理新页/是否建会话”，不会在状态库中制造“静默”标记；因此它不影响 schema，也不会自动把页面标记为完成。

---

## 10. 常见状态排障与操作对照

| 场景 | 状态库中的表现 | 处理方式 |
|---|---|---|
| 首次 run，所有页面 | 无 `sessions` / `pages` 行 | 正常处理；或 `mark-seen` 跳过历史页 |
| 静默期内首次见到笔记 | 不建会话、不写页面 | 等待下次定时 run |
| 静默期内已有会话 | 保留已有行；新页不登记 | 未完成轮次仍会续做；新页下一轮处理 |
| AI 请求失败/截断 | `pending_ai`，`error` 非空 | 下次 run 先续做，重新请求模型 |
| 回复已保存但上传失败 | `pending_upload`，`error` 非空 | 下次 run 只重新渲染/上传，不再调模型 |
| 上传成功 | `complete`，`error` 清空 | 不再处理；恢复投递需手动改回 `pending_upload` |
| 目标目录变更且仍有待办 | `sessions.target_folder_id` 仍为旧目标 | `status --remove-source <id>` 清状态后重跑，或改回原目标 |
| 输出笔记主键冲突 | `_upload_bundle()` 调用 `replace_output_file_id()` | 自动换新 fileId 重试一次 |
| schema 升级（旧库 `user_version != 2`） | 可写打开时丢弃旧表；只读查看按空库处理 | 下次 run 重建，页面重新成为待处理；可 `mark-seen` 跳过 |
| 急停 | `stop` JSON 标记存在；SQLite 不变 | `run --resume` 或重新 `configure` 清除标记 |
