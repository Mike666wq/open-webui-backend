# 发布前兼容与标记续轮写路径优化（本回合报告）

分支 `codex/chat-performance`，未提交、未推送、未改中央计划、未动前端。所有测量使用临时数据库与本地合成上游，未接触真实凭据或生产环境。

## 一、发布前必验的两项兼容

### 1. 能力声明 `features.chat_message_delta`

`GET /api/config`（登录态）现在返回 `features.chat_message_delta: true`（`main.py`）。前端 `supportsChatMessageDelta` 用 `=== true` 比较，因此必须是布尔字面量。

该字段只是能力声明，**不会**触发回填：验证脚本在声明之后断言 `chat` 表仍为空（全新库）且没有任何 `messages_normalized_at` 被置位。回填仍只能由 `scripts/backfill_chat_messages.py` 手动触发。

### 2. 旧式整历史写入不再假成功

已标记（行权威）会话收到带 `history`/`messages` 的整块保存时：

- 在**任何写入之前**返回 `409`，`detail = {'code': 'chat_history_not_writable', 'message': ...}`（常量 `MARKED_CHAT_HISTORY_ERROR`）；
- 不会半写入：`title`、`models`、`params` 等都不落地（事务内抛错回滚）；
- 未标记会话的整块保存行为不变；
- 正式 delta 路径不变：新前端发出的请求体只有 `chat: {models, params, files}` + `message_delta`，不带 `history`；即便带了 `history`，路由在标记会话上也会先剥掉消息键再写，delta 照常生效。

`update_chat_by_id` 原本 `except Exception: return None`，会把拒绝变成 500；现在 `except HTTPException: raise` 保证状态码与错误码原样到达客户端。

这是**有意的合同变更**：旧版返回 200 但丢弃内容（见 `docs/MARKED_CHAT_WRITE_COMPATIBILITY.md` 旧表），会让调用方误以为保存成功。

## 二、标记续轮写路径的重复读取/整块拷贝

### 定位

`chat_latency` 的 `turn_write` 阶段里，随历史长度增长的只有一处：每轮把 `{'models': ...}`（以及可选 `files`）写回 `chat` 表时，`Chats.update_chat_by_id` 会把 `chat.chat` 整个解码、合并、再编码，然后 `hydrate_normalized_history` 又重建一遍消息映射。模型层实测（隔离进程，500 / 2500 条）：

| 操作 | 500 | 2500 |
| --- | ---: | ---: |
| `insert_chat_turn`（标记，含行写） | 1.86 ms | 2.22 ms |
| `update_chat_by_id({'models'}, touch=False)` | 5.38 ms | 24.30 ms |
| 仅 `SELECT chat` 取 blob | 0.69 ms | 2.45 ms |
| `get_chat_by_id`（入口读） | 4.83 ms | 22.24 ms |

也就是说：写消息本身是常数级，回归几乎全部来自「为了存几个小键而整块读写 1.5 MB 历史」。

### 改动

1. `Chats.patch_chat_metadata_by_id(id, patch, *, touch, hydrate)`：标记会话用数据库的 JSON 函数直接改键（SQLite `json_set` + `json(...)`，PostgreSQL `jsonb_set(..., text[], jsonb)`），不解码、不建模型；未标记会话、带 `history`、或无法作为 JSON 路径的键，自动回退到旧的合并路径。
2. 回合热路径 `main.py` 改用该方法（`load_chat=False` 语义），并把 `update_chat_variables_by_id` 换成 `load_chat=False` 的纯列写入（原先 `session.get` 会把整块历史解码两遍）。
3. 保存路由 `POST /api/v1/chats/{id}`：标记会话走同一补丁；带 delta 时不额外 hydrate（delta 的返回值就是完整会话）。

### 结果（真实入口 `scripts/bench_chat_latency.py`，8 轮，三次独立采样）

`turn_write_ms` p50：

| 历史 | P3（协调者独立复测） | 本候选（三次采样） |
| --- | ---: | ---: |
| 500 条 | 33.6 ms | 28.5 / 28.8 / 29.8 ms |
| 2500 条 | 71.4 ms | 49.3 / 50.5 / 57.0 ms |

元数据补丁 vs 旧合并路径（`scripts/verify_chat_write_compat.py`，8 轮，p50）：

| 数据库 | 历史 | 旧合并+重写 | 元数据补丁 |
| --- | ---: | ---: | ---: |
| SQLite | 500 | 2.96 ms | 0.63 ms |
| SQLite | 2500 | 11.18 ms | 1.20 ms |
| PostgreSQL | 500 | 4.47 ms | 2.70 ms |
| PostgreSQL | 2500 | 19.63 ms | 11.18 ms |

同一脚本逐键断言两种写入的存储结果一致（`equivalence: true`，覆盖 list/dict/嵌套/null/`files`/`title`）。

TTFT 与整体未回归：500 条首推理 p50 43.2–43.6 ms、首正文 74.0–74.2 ms；2500 条首推理 48.5–49.4 ms、首正文 79.1–79.9 ms。

## 三、复测命令

```sh
# 兼容门禁（真实 HTTP 入口，临时库，两种数据库）
.venv/bin/python scripts/verify_chat_write_compat.py
.venv/bin/python scripts/verify_chat_write_compat.py --postgres      # 需临时 uv pip install pgserver==0.1.4
.venv/bin/python scripts/verify_chat_write_compat.py --sizes 500 2500 --runs 8

# 续轮延迟（标记会话；BENCH_NORMALIZE_CHATS 是唯一置标记的开关）
BENCH_NORMALIZE_CHATS=1 CHAT_RESPONSE_STREAM_SNAPSHOT_INTERVAL_MS=50 \
  .venv/bin/python scripts/bench_chat_latency.py --history-messages 2500 --runs 8

# 逐方法剖析（同一轮内各模型调用）
BENCH_NORMALIZE_CHATS=1 .venv/bin/python scripts/profile_chat_turn.py --history-messages 2500 --runs 6

# 回归
.venv/bin/python -m unittest discover -s tests
.venv/bin/python scripts/check_source.py
```

`bench_chat_latency.py` 这次把合成上游的请求体上限从 aiohttp 默认 1 MiB 调到 64 MiB：2500 条历史本来就会被 413 拒绝（`Maximum request body size 1048576 exceeded`），此前 2500 场景无法跑完。这是夹具修复，不影响产品路径。

## 四、限制与未完成

1. **仍高于 P1**：500 条 28.5–29.8 vs 21.5，2500 条 49.3–57.0 vs 37.9（SQLite）。剩余差距主要来自每次入口读的 `chat` 行解码（2500 条约 1.5 MB JSON，`get_chat_by_id` 22 ms，其中行映射重建约 10 ms 是服务 2500 条消息本身必需）。要再往下压，必须让标记会话不再在 blob 里保存 `history`——但 `/stats/usage` 与 `_process_chat_for_export` 仍直读 `chat.chat.history`，`snapshot_chat_dict` 之外的导出路径也依赖它，属于独立小批。
2. **PostgreSQL 上补丁仍随历史增长**（2.7→11.2 ms）：`jsonb_set` 需要服务端重建整份 JSONB 文档，省掉的是 Python 侧解码/校验，不是数据库侧重写。
3. **`turn_write` p95 在 2500 条时可达 181–202 ms**：SQLite 每轮至少两次写同一行（补丁 + 指针/`updated_at`），单行 1.5 MB 时偶发慢写。未在本批改变行锁或写入次数。
4. **旧客户端行为变化**：标记会话的整块保存由「200 且丢弃」变为「409」。发布顺序仍是后端 → 前端 → 回填；回填前旧客户端不会遇到该错误（未标记会话路径不变）。
5. 未测 Android/桌面端真实客户端；未在真实 Redis 之外的部署环境验证；没有获准的供应商测试连接，未做真实模型对比。
6. `scripts/profile_chat_turn.py` 与 `--history-messages` 是本批新增的仓库内工具，用于替代已失效的 `/tmp` 夹具。

---

## 五、独立验收阻断的修复（第二轮）

### 1. JSON 补丁的注入面

`_json_key_patch_expression` 不再把调用方键拼进 SQL：

- 新增固定集合 `MARKED_PATCH_KEYS = {models, params, files, tags, title}`；集合之外的键整体回退到旧的合并路径（`update_chat_by_id`），永远不会进入 SQL 文本。
- PostgreSQL 的路径参数改为**有类型的绑定参数**（`bindparam([key], type_=ARRAY(Text()))`），SQLite 只用白名单常量拼 `$.key`。
- 值仍然走 `sanitize_data_for_db`（`_clean_null_bytes` 的同一实现），`title` 也单独清洗，保持既有行为。

回归：`test_metadata_patch_matches_merge_path_and_sanitizes`（含嵌套 null 字节，逐键比对原地补丁与合并路径）、`test_metadata_patch_falls_back_for_unknown_keys`、脚本里的 `equivalence` 断言在 SQLite 与 PostgreSQL 上都是 `true`。

### 2. 搜索摘要的 generator 耗尽

`build_search_snippet` 在按 needle 循环前把内容物化一次（`tuple(contents)`）。此前 `chat_search_snippet` 传的是生成器，首个完整短语未命中就把语料耗尽，后续分词永远找不到，未标记会话的多词检索返回 `null` 摘要。回归：`test_snippet_matches_split_words_without_the_phrase`。

### 3. delta 与元数据的事务一致性

- `apply_message_delta_by_id(..., chat_patch=...)`：同一请求的非消息键在**delta 的同一事务**内写入，delta 被拒绝时元数据不会单独落库。回归：`test_refused_delta_does_not_persist_request_metadata`（409 后 `models` 未被写入）。
- 所有请求的改动都被拒绝时返回 `409`，`detail.code = "chat_message_delta_not_applied"`，`detail.skipped` 逐条给出 `conflict` / `foreign_message` / `still_generating` / `stale` / `missing_parent` / `invalid_role` / `no_change`。此前是 200 + 静默丢弃，前端会以为已保存。
- 部分生效仍是 200（前端本就会重新拉取）。**这是一项需要与前端确认的合同变更**：`persistMessageDelta` 的 `catch` 会对 409 弹「保存失败」提示；如果希望区分「过期」而不是「失败」，前端需要读取 `detail.code`。

### 4. 每轮元数据并入既有事务

`insert_chat_turn(..., chat_fields=..., chat_variables=...)`：标记会话把 `models`/`files`/`variables` 与消息、指针合并成**一次**行更新；未标记会话仍在同一事务里合并进 blob。实测每轮 `chat` 行 UPDATE 从 3 次降到 **1 次**（`SELECT` 4 次不变）。

影响范围：仅 `main.py` 的回合写入段、`insert_chat_turn` / `_insert_marked_chat_turn` / `_touch_marked_chat` 的签名（新增可选参数，默认 None）。其它调用方（导入、分享、笔记、续写分支）走原有分支，行为不变。

### 5. 指标（含 p95 与 2500 条整轮）

采样时主机负载 `load average: 4.30`（共享机器），因此 p95 波动大，下表给出多次采样的区间而不是单点：

| 历史 | 指标 | 本候选（p50 区间） | p95 观察 |
| --- | --- | --- | --- |
| 500 | turn_write | 23.9 / 24.6 / 29.7 ms | 24.4–293.8 ms |
| 500 | 整轮 total | 183.6–199.4 ms | 188.9–464.7 ms |
| 2500 | turn_write | 46.0 / 52.5 / 96.1 ms | 178.4–600.7 ms |
| 2500 | 整轮 total | 253.0 / 265.8 / 400.5 ms | 410.4–912.5 ms |

相比上一轮（500 p50 28.5–29.8、2500 p50 49.3–57.0）中位数略有改善，但**2500 条的 p95 仍受单行 1.5 MB 写放大与主机负载主导**，本批没有改变写入次数以外的持久化形态。建议协调者在空载机器上串行复测后再定阈值。

---

## 六、第三轮：三个复核回归

### 1. 未标记消息编辑分支（`edit_message_output`）

上一轮把「回合元数据并入事务」的替换打到了两处相同代码上，未标记分支因此引用了它没有的 `chat_fields` / `chat_variables`，工具结果更新会 `NameError`。已恢复为只写 `history`。`ruff check --select F821` 在三个改动文件上全部通过（仓库仅剩 `utils/knowledge_import_lifecycle.py:46` 一处既有告警，未修改该文件）。回归：`test_unmarked_tool_result_edit_writes_history_only`（真实打开上下文、改消息、退出）。

### 2. owner / 协作者的元数据门禁

- 只有 owner 的回合会把 `models`/`files`/`variables` 传进 `insert_chat_turn`；协作者传 `None`，不写 owner 的键。
- `if chat.user_id == user.id:` 恢复外层判定：owner 只跳过「已随回合写入」的那次元数据更新，**任务处理仍留在 owner 分支**；非 owner 保持原来的任务过滤分支。

验证：`test_owner_turn_writes_metadata_in_the_same_transaction`、`test_collaborator_turn_does_not_write_owner_metadata`（协作者经 `share_mode='continue'` 共享 + 读授权走真实写权限路径），以及真实 HTTP 入口 `bench_chat_latency.py --history-messages 500/2500`（owner 轮次全部完成、无后台错误）。

### 3. delta 请求的写入前拒绝与指针

| 请求 | 返回 |
| --- | --- |
| 标记会话 + `message_delta` + 未知 metadata 键 | `400` `chat_metadata_key_unsupported`，`keys` 列出被拒键，**任何写入之前**返回 |
| 标记会话 + 纯元数据（无 delta）+ 未知键 | 200，旧合并路径（不变） |
| 标记会话 + 仅无效 `currentId` | `409` `chat_message_delta_not_applied`，`skipped={"currentId":"unknown_current_id"}` |
| 标记会话 + 全部改动被拒（含随行的合法元数据） | `409`，元数据不落库 |
| 部分改动生效 | `200`，生效部分已落库，被拒项只记日志 |

**部分生效的约定**：响应体仍是完整会话（前端据此重同步 `persistedChat`），不额外返回 `skipped`；只有「全部被拒」才是 409。若前端希望区分「过期」与「失败」，读 `detail.code` 即可，无需改响应模型。

### 4. 本轮实测（真实入口，8 轮）

| 历史 | turn_write p50 / p95 | 整轮 total p50 |
| --- | --- | --- |
| 500 | 23.9 / 24.4 ms | 185.6 ms |
| 2500 | 45.9 / 178.7 ms | 249.7 ms |

`background_errors: []`，两档均完成全部轮次。

---

## 七、第四轮：跨仓合同补齐

### 1. `messages_normalized_at` 进入 `ChatResponse`

`GET /api/v1/chats/{id}`、`POST /api/v1/chats/{id}`、`POST /api/v1/chats/new` 的响应现在都有可空 `messages_normalized_at`；未标记为 `null`，已标记为整数时间戳。共享快照（`shared_chat_response`）不带该字段的值（保持 `null`）。读取路径不改数据：测试与验证脚本都断言 GET 之后 `messages_normalized_at` 仍为空（无隐式回填）。

### 2. 标记 delta 改为整批原子

`_apply_marked_message_delta` 重构为「先校验、后写入」：任何被拒绝的实际改动都会在写入前抛出 `409`，staged 的 insert/update、`title`、`variables` 全部不落库。真正的 no-op（重复提交已生效内容、指针指向当前值、空 delta）仍是 `200`。

**这改变了此前「部分生效」的保证**，受影响的测试（均由本仓 P2 编写，不是外部调用方）已改为断言原子性：

| 测试 | 原断言 | 现断言 |
| --- | --- | --- |
| `test_marked_delta_cannot_resurrect_deleted_message` | 陈旧插入被跳过，同批的另一条编辑仍生效（200） | 整批 409 `{'m-a1': 'stale'}`，同批编辑回滚；单独重发该编辑则 200 |
| `test_marked_delta_protects_foreign_and_identity_fields` | 他人消息被跳过，自己的消息仍可编辑（200） | 整批 409 `{'m-a2': 'foreign_message'}`，自己的消息保持不变；单独编辑自己消息仍 200 |
| `test_marked_delta_rejects_cycle` | 非法父被忽略，其余字段仍写入（200） | 409 `{'m-u1': 'invalid_parent'}`，父与内容都不变 |

生产调用点只有 `routers/chats.py::update_chat_by_id`（`message_delta` 入口），没有其它调用方。

若前端更希望「部分成功可见」，替代方案是保持 200 并在响应体外加结构（需要改 `ChatResponse`）：`{"applied": [...], "skipped": {...}}`。这需要与前端约定新字段，本批未采用。

### 3. `currentId` 省略 vs 显式 null

- 省略：不动指针（`test_noop_and_idempotent_writes_still_answer_200`、`test_pointer_null_semantics`）。
- 显式 `null` 且树非空：`409` `{'currentId': 'cannot_clear'}`，指针不变，不假装清空。
- 显式 `null` 且树为空：接受，指针为 `null`（可表示的真实状态）。
- 显式 id 但不存在：`409` `{'currentId': 'unknown_current_id'}`。

前端 `planHistoryWrite` 只在指针真的移动时才带 `currentId`（`pointerMoved ? currentId : undefined`），与上述语义一致。

### 4. 本轮验证

- 全量 `unittest discover`：**188 项 OK**（其中 `tests.test_chat_marked_message_delta` 25 项）。
- `scripts/verify_chat_write_compat.py`：SQLite 与 PostgreSQL 均通过，新增 GET/POST 形状断言（标记/未标记、读取不回填）与既有 400/409 断言。
- `ruff --select F821`：三个改动文件 0 命中；`F841` 计数与 HEAD 完全一致（main 2、models/chats 1、routers 2，均为既有）。
- `check_source.py` 407 文件；`git diff --check` 干净；`uv.lock` 未变，pgserver 已卸载。

---

## 八、第五轮：批量换父的整树校验

### 结论

原实现逐条把「新父」对着**更新前的父链**校验，两个方向都会错：

- **误拒**：`A` 原本在 `C` 之下（`C→B→A`），同批又把 `C` 移到 `R` 之下。单独看 `A→C` 像是成环，实际最终树是森林。
- **漏判**：`A` 与 `M` 互指（`A.parent=M` 且 `M.parent=A`），两条单独都能走到根，合起来才成环。

### 修复

`_apply_marked_message_delta` 在写入前先算「这批 delta 之后每个被移动节点的最终父链」（本批移动优先 → 新增消息 → 已存行），只沿被触碰的链路走并缓存已确认安全的节点；发现环就按原子规则返回 `409`，`skipped` 指向成环节点，`invalid_parent`。

成本只与受影响的链路成正比（按节点惰性取父，不建整表映射）；`moved` 为空时整段跳过，**普通完成/流式写入路径没有变化**（它本来就不经过 delta 入口）。

### 回归

| 测试 | 覆盖 |
| --- | --- |
| `test_batch_reparent_is_validated_by_its_final_links` | 三个合法移动一起提交（`A→C`、`C→R`、`B→R`）应成功；旧实现会误拒 |
| `test_batch_reparent_cycle_is_refused_atomically` | 互指两条合起来成环 → 409，一行未改；以及单条「移到自己的后代下」→ 409 |
| `test_unmarked_delta_keeps_server_produced_fields` | 未标记会话里带 `output`/`usage`/`statusHistory`/`info`/`files`/`model` 的消息只改 `content`，其余字段逐项不变 |

全量 **191 项 OK**；`scripts/verify_chat_write_compat.py` 在 SQLite 与 PostgreSQL 均通过；`ruff --select F821` 改动文件 0 命中。

---

## 九、发布 CI 的分层修正

`checks` job 只安装 Python 3.11、不装应用依赖，却跑 `discover -s tests`，因此两个导入应用的模块在裸解释器上直接报错（`fastapi` / `typer`）。修正为显式两层，产物不变、无跳过：

| 层 | 位置 | 模块 | 用例 |
| --- | --- | --- | --- |
| `checks` | 裸 Python 3.11（无依赖） | `tests/` 中除下列两个模块外的全部 | 115 |
| `runtime` | `resource-lifecycle`（固定镜像 `ghcr.io/open-webui/open-webui:v0.12.2@sha256:10e6…`） | `test_chat_message_normalization`、`test_chat_marked_message_delta` | 76 |

合计 191，与原冻结结果一致。

`scripts/run_unit_tests.py` 是两层唯一入口：

- `--layer checks` 发现全部模块后剔除运行时模块；新加的依赖模块若未登记，会在 `checks` 里导入失败（红），不会被静默漏掉。
- `--layer runtime` 用 `loadTestsFromNames` 显式加载；模块改名/删除会直接报错。
- 两层都断言 `skipped == 0`：缺依赖不允许伪装成跳过。

工作流改动：`checks` 的 `Run foundation unit tests` 改用 `--layer checks`；`resource-lifecycle` 新增 `Run application unit tests` 步骤跑 `--layer runtime`（在既有 `python` 环境里，与脚本套件同一镜像、同一 SQLite 依赖）。
