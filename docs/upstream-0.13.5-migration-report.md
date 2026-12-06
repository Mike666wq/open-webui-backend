# 上游基线迁移 0.12.2 → 0.13.5（实施报告）

**状态：已合并并发布。** 分支 `codex/upstream-0.13.5` 已合入 `main`（`a25bab3` Rebase onto official Open WebUI 0.13.5），线上为 `7b8589e`。

| 产物 | 结果 |
| --- | --- |
| 前端 | `frontend-d245525037c8`，ZIP sha256 `6f55cbc9…`，manifest `fefe998f…` |
| Android | APK v0.2.76，versionCode 200213，同 keystore `61cc7ba4…` |
| 后端镜像 | `sha-7b8589e5` @ `sha256:90195e69…`（amd64 + arm64），冒烟 sourceCommit `d245525037c8`、6064 文件，`latest` 已提升 |

发布前工作树规模：161 改、75 增、15 删。

上游：`open-webui/open-webui` v0.13.5 `926f826eaef6179c092a936eede6c7363e425975`，源码包 sha256 `c4852dcc70f6621f03415b1db0e0ca10bb26cfa2eadde413545b9bb9b5fc653c`，基础镜像 `ghcr.io/open-webui/open-webui:v0.13.5@sha256:e0dc5a8b…f2a22`（`Dockerfile` 已同步）。

## 一、need3way（42 个）

| 处理 | 数量 | 文件 |
| --- | --- | --- |
| 取上游整份（聊天写路径与观测入口） | 9 | `models/chats.py`、`models/chat_messages.py`、`routers/chats.py`、`utils/middleware.py`、`main.py`、`utils/chat.py`、`utils/context_compaction.py`、`utils/subagents.py`、`README.md` |
| 三方合并后自洽（保留双方改动） | 20 | `config.py`、`env.py`、`models/{access_grants,files,knowledge,notes,shared_chats,users}.py`、`retrieval/utils.py`、`retrieval/vector/dbs/chroma.py`、`routers/{audio/__init__,channels,models,openai,retrieval,tasks}.py`、`tools/knowledge_fs.py`、`utils/{asgi_middleware,auth,task}.py` |
| 合并结果不自洽 → 取 fork 版，再按 F821/运行期缺名补上游符号 | 11 | `retrieval/loaders/main.py`、`routers/{files,folders,images,knowledge,notes}.py`、`socket/main.py`、`tools/builtin.py`、`utils/{access_control/files,models,tools}.py` |
| 保留 fork | 2 | `Dockerfile`（改基础镜像行）、`.gitignore` |

对取上游的 9 个文件，回补了 fork 的非聊天补丁（逐个说明）：

- `routers/chats.py`：共享会话附件 ACL（`_shared_chat_file_ids`/`_shared_chat_file_allowed`/`_filter_shared_chat_files` + 在 `shared_chat_response` 调用）；删除路由改走 `legacy_delete`/`legacy_delete_many`（保留内部子会话级联）；`unshare_all_chats` 走资源服务。
- `main.py`：`workspace_loop` 路由在 notes catch-all 之前挂载；shutdown `drain_indexing()`；`ResourceContextMiddleware`（viewer 作用域）；fork 能力位 `enable_provider_connections` 等四项；`verify_chat_ownership` 恢复「可写共享也能完成」的判定。
- 其余（`middleware.py`/`chat.py`/`context_compaction.py`/`subagents.py`）：未回补，聊天链路按上游实现。

## 二、删除清单（被上游取代）

- `utils/chat_history_cache.py`、`utils/response_stream_snapshot.py`、`utils/chat_latency.py`
- `migrations/versions/c7d81e4a2f90_add_chat_message_ext_and_normalized_at.py`
- `scripts/backfill_chat_messages.py`、`verify_chat_write_compat.py`、`bench_chat_latency.py`、`profile_chat_turn.py`
- `tests/test_chat_history_cache.py`、`test_chat_marked_message_delta.py`、`test_chat_message_normalization.py`、`test_response_stream_snapshot.py`、`test_chat_latency.py`
- `routers/terminals.py`、`utils/terminals.py`（上游 0.13.5 移除；`builtin.py`/`utils/tools.py` 的调用改指 `utils.machines` 的 `is_machine_ref`/`strip_machine_prefix`/`get_machine_skill`/`load_machine_skill`）
- `routers/chats.py` 的 `message_delta` 入口、`ChatMessageDelta`、`MARKED_PATCH_KEYS`/`patch_chat_metadata_by_id`、`messages_normalized_at` 归一化与 `ChatResponse.messages_normalized_at` —— 全部随上游文件消失

**chat_latency 观测：放弃**。0.13.5 的流式主体改写（`delta_count`/`stream_body_handler` 结构变了），最小移植需要改上游热路径，按决策表放弃并在本报告标注。

## 三、迁移链

新增合并修订 `0c7e5b1a9d24_merge_chat_message_and_provider_registry.py`（`down_revision=('5e7a2c9d4b13','b4e91d2c7a30')`）：上游把 `5e7a2c9d4b13`（消息行权威）挂到 `d2f86c0b41ae`，fork 的 provider registry `b4e91d2c7a30` 挂到 `c46b7280a1f9`，两条共享祖先且互不触碰表结构。临时 SQLite 上从零升级通过（770 条路由的应用可正常导入）。

## 四、元数据与 CI

- `backend.upstream.json`：版本/commit/源码包 sha256/基础镜像/runtimeRequirementsSha256 全部按 0.13.5 实测值更新。
- `pyproject.toml`、`uv.lock`、`backend/requirements*.txt`、`package.json`：取 0.13.5；`uv sync --no-install-project` 成功（uvicorn 0.54、aiohttp 3.14.5、mcp 2.3.0、asyncssh 2.24.1 等）。
- CI 两层结构保留；`scripts/run_unit_tests.py` 的 `RUNTIME_MODULES` 变为空：0.13.5 之后 `tests/` 里已没有导入应用的模块（相关的聊天测试随写路径删除，覆盖转移到脚本套件），`runtime` 层保留为空壳以免未来再有模块静默压垮 `checks`。

## 五、测试数字

| 门 | 结果 |
| --- | --- |
| `run_unit_tests.py --layer checks` | **77 通过**，0 失败/0 跳过（裸 Python 与 venv 一致） |
| `run_unit_tests.py --layer runtime` | 0 项（模块清单为空，见上） |
| `scripts/test_resource_lifecycle.py` | **43 项通过**，exit 0 |
| `scripts/test_provider_runtime.py` | **292 通过 / 10 失败**（分类见下） |
| `scripts/test_provider_chat_integration.py` | **失败**：`POST /api/chat/completions` → 400 `Model not found`（提供商模型目录未接入上游模型管线，见阻塞项） |
| `scripts/test_resource_postgres.py` | 未跑：本机无 PostgreSQL，留给 CI |
| `scripts/check_source.py` | **仅**因 `frontend.lock.json` 仍指 0.12.2 失败；其余断言通过（450 个 Python 文件） |
| `compileall backend/open_webui` | 通过 |
| `ruff --select F821` | 仅剩 `utils/knowledge_import_lifecycle.py:46` 的既有 `File` 前置引用（origin/main 即如此） |

`test_provider_runtime` 的 10 个失败：

- **环境（5）**：`test_recordings` 系列（浏览器 webm、任务移除、取消后不建笔记、完成后单笔记、配置变更丢弃检查点）——本机无 `ffmpeg`/`ffprobe`，CI 镜像自带。
- **需改写（1）**：`test_chat_continuation_and_export_regressions.ChatSearchSQLTests` 与分页断言已按 0.13.5 语义重写（搜索改为匹配 `chat_message` 行；`get_chats` 不再在语句里分页）；剩余 `test_missing_auxiliary_model_is_visible_during_search` 断言「缺辅助模型要抛 HTTPException」，上游改为容错，需要产品确认后改写。
- **真实缺口（4）**：`test_attach_only_image_is_placed_without_vectorization`、`test_content_route_matrix_rechecks_source_knowledge_and_lifecycle`、`test_retrieval_processing_cannot_move_import_to_another_collection`（知识导入/目录归属）、`test_responses_payload_drops_preview_unsupported_fields`（ChatGPT SIWC 载荷里 `instructions` 丢失）。

## 六、剩余风险与被阻塞项

1. **提供商模型目录（阻塞 `test_provider_chat_integration`）**：`utils/models.py` 保留了 fork 的 `load_provider_models`/`get_request_models`，但 0.13.5 的模型管线（`main.py`、`openai.py`）不再调用它们，导致 `/api/chat/completions` 认不出 provider 模型。需要把提供商目录并入上游的模型装配点，属于产品级接线，未在本轮盲改。
2. **前端锁**：`frontend.lock.json` 仍为 0.12.2/6a18585，`check_source` 因此失败；前端仍验收中，后端不能单方面改。`chat_message_delta` 能力位**没有**回补——上游自带服务端 diff，前端锁定 0.13.5 后应改回整历史保存。
3. **11 个「取 fork 再补符号」的文件**：用 F821 + 运行期缺名驱动补齐，编译与主流程可用，但不等于逐行语义等价；其中 `routers/images.py` 保留了 fork 版，**未合入** 0.13.5 的 provider media/image config 新逻辑。
4. **`chat_latency` 观测已删除**（见二），后续若仍需要，要按 0.13.5 的流式结构重写。
5. 未跑 PostgreSQL 迁移/契约套件（本机无 PG）；未提交、未推送、未部署、未改计划。

---

# 第二轮：阻塞与缺口处理

## 1. 提供商模型目录接线（原硬阻塞，已解除）

**根因**：0.13.5 的模型装配只读 `app.state.MODELS`。fork 的提供商目录放在 `request.state.provider_models`（私有、按请求缓存），原来由 fork 的 `main.py`/`utils/chat.py`/`utils/middleware.py` 三处 `load_provider_models` + `get_request_models` 叠加到 `app.state.MODELS` 之上；取上游版本后这三处接线全部丢失，于是 `/api/chat/completions` 在 `request.app.state.MODELS` 里查不到 `provider:<connection>:<model>`，直接 `Model not found`。

**改法**（三处，语义与 fork 一致——目录仍只挂在 `request.state`，不写 `app.state`/Redis）：

- `utils/chat.py` `dispatch_chat_completion`：`model_id not in models` 时才 `await load_provider_models(request, user)`，并把私有目录叠在共享目录之上（共享目录优先）；`provider:` 前缀或带 `provider_model_id` 的模型直接走 `providers.provider_chat_completion`。
- `main.py` `/api/chat/completions`：入口 `await load_provider_models(request, user)`，模型存在性/取值/`base_model_id`/fallback 判定改用 `get_request_models(request)`。
- `utils/middleware.py` `process_chat_payload`：同样的叠加，保证任务模型选择、系统提示与过滤器阶段看到同一份目录。

**验证**：`scripts/test_provider_chat_integration.py` 从 `400 Model not found` → **exit 0**，`{"provider_chat_integration": "passed"}`，覆盖 `real_http_forwarding`、`stable_model_routing`、`private_admin_isolation`、`cross_user_invoke_denied`、`request_cache_isolation` 等检查项（含真实 HTTP 转发到本地 mock provider）。

## 2. 四个真实缺口（已恢复）

| 位置 | 根因 | 改法 |
| --- | --- | --- |
| `models/knowledge.py:get_files_with_directory_ids` | 合并后按两元组解包，而查询返回 9 列；异常被 `except: return []` 吞掉，知识库文件/目录归属整体为空 | 改为 `FileModel.model_validate(row._mapping)` + `row.directory_id`，可见性判定用整行 |
| `routers/models.py:_verify_knowledge_file_access` | 取上游后变成 id 级 `has_access_to_file`，且 admin 直接放行；托管导入文件的「源知识库回收」判定被绕过 | 恢复 fork 的行级 `can_access_file_row`，去掉 admin 短路 |
| `routers/retrieval.py:process_files_batch` | 合并后多了一段 `file-{id}` 分块复用，会用客户端命名的上传体覆盖服务端已持久化正文 | 删除该复用分支，批处理只用服务端正文 |
| `utils/chatgpt_auth.py:build_chatgpt_responses_payload` | 通用转换器把 system 折成 `developer` 输入项，SIWC 只认顶层 `instructions` | 把首个 system/developer 输入项提升回 `instructions` |

另外两处同类静默失败也一并修了：

- `models/chats.py:update_chat_by_id`：合并历史时 `updated['history']['messages'][mid]` 在消息被调用方丢弃时 KeyError，被 `except: return` 吞成「成功但没写」；改为 `merged_messages.get(mid)`。
- 同函数 `except` 增加 `log.exception('Failed to update chat %s', id)`（该测试断言的存在意义就是失败必须留痕）。
- `routers/knowledge.py:export_knowledge_by_id`：合并出两段打包逻辑，带 ACL 校验的那段结果被丢弃、不带校验的那段才真正写出——等于导出绕过访问控制。改为先 await 校验再同步打包。

## 3. 测试门

| 门 | 结果 |
| --- | --- |
| `run_unit_tests.py --layer checks` | **77 通过**，0 失败 / 0 跳过（裸 Python 与 venv 一致） |
| `run_unit_tests.py --layer runtime` | 0 项（`tests/` 已无导入应用的模块，层保留为空壳） |
| `scripts/test_resource_lifecycle.py` | **43 通过**，exit 0 |
| `scripts/test_provider_chat_integration.py` | **exit 0 / passed** |
| `scripts/test_provider_runtime.py` | **296 通过 / 16 失败**（全部为 ffmpeg/ffprobe 环境缺失，见下） |
| `scripts/test_resource_postgres.py` | 未跑：本机无 PostgreSQL，留给 CI |
| `scripts/check_source.py` | 仅因 `frontend.lock.json` 仍指 0.12.2 失败（前端未发布）；其余断言通过，450 文件 |
| `compileall backend/open_webui` | 通过 |
| `ruff` | 改动文件相对 0.13.5 与 origin/main **双基线均无新增告警**（按 code+函数名比对） |

`test_provider_runtime` 的 16 项失败全部落在 `test_recordings.py`，根因统一：`utils/recordings.py:authorize` 在 `stt=True` 时先检查 `ffmpeg`/`ffprobe`，本机两者都不存在 → 一律 `503`（上传探测、时长校验、ASR 格式、权限顺序、取消、断点续跑等用例在授权阶段就被拦下）。CI 镜像自带 ffmpeg/ffprobe；未安装系统软件。

`test_missing_auxiliary_model_is_visible_during_search` 结论：**恢复 fork 行为**。0.13.5 的 `chat_web_search_handler` 把 `generate_queries` 的 409 一并吞进通用 `except`，用户看不到「未配置辅助模型」。已恢复 `except HTTPException` 分支，发 `auxiliary_model_missing` 状态事件后用原问题搜索；该模块 19 项全绿。

## 4. 仍被阻塞

1. ~~`frontend.lock.json` 仍为 0.12.2~~ —— **已随发布解决**：前端 `frontend-d245525037c8` 发布后 lock 指向 0.13.5，`check_source.py` 的 `Frontend/backend compatibility mismatch` 随之消失。
2. **`chat_message_delta` 能力位未回补**：上游自带服务端 diff，前端锁到 0.13.5 后应改回整历史保存。
3. **11 个「取 fork 再补符号」的文件**：以 F821 + 运行期缺名驱动补齐，编译与主流程可用，但不等于逐行语义等价；`routers/images.py` 保留了 fork 版，未合入 0.13.5 的 provider media/image config 新逻辑。
4. **`chat_latency` 观测已删除**：0.13.5 流式主体结构变化，最小移植需改上游热路径，按决策表放弃。
5. 未跑 PostgreSQL 迁移/契约套件；未提交、未推送、未部署。

---

# 第三轮：CI 偶发 `database is locked` 的测试隔离修复

**现象**：`main` 运行 47603323831 的 `resource-lifecycle` 失败一次，7 个 error 全是 `sqlite3.OperationalError: database is locked` / `Could not refresh instance '<ProviderConnection>'`，集中在 `test_provider_custom_options.py` 与 `test_provider_registry_v2.py`；同代码在 PR 与重跑中通过。

**根因**（在本机用池计数定位，非猜测）：`utils/providers.py:_schedule_catalog_refresh` 用 `asyncio.create_task` 发起后台目录刷新。任务若在它的事件循环关闭时仍停在 `get_async_db_context()` 里，其池化连接**不会归还**；这条残留连接继续持有 SQLite 的写事务（WAL 下表现为占用写锁），于是**下一个**测试模块（provider 用例在同一进程里共享一个 db 文件）撞上 `database is locked`。这解释了三件事：为什么是偶发、为什么换到 PR 就过、为什么失败的测试与自己的代码无关。

本机复现证据：逐用例统计 `async_engine.pool.checkedout()`，`test_disabled_model_is_hidden_but_stays_in_the_whitelist` 等用例结束时稳定残留 2 条连接且 `_catalog_refresh_tasks` 仍有 1 个未完成任务。把 `DATABASE_SQLITE_PRAGMA_BUSY_TIMEOUT=0`（零等待，等于关闭“靠等待躲开锁”）后仍能稳定触发同类失败，说明不是超时太短，而是锁真的被残留会话持有。

**改动**（无重试、无吞错）：

| 文件 | 改动 |
| --- | --- |
| `utils/providers.py` | `_schedule_catalog_refresh` → `async def`，两个调用点 `await`（任务仍在后台跑，只是调度点可等待）；新增 `drain_catalog_refresh_tasks()`，等待在飞任务结束、清空注册表 |
| `main.py` | shutdown 在关闭连接池前 `await drain_catalog_refresh_tasks()`（与既有 `drain_indexing()` 并列） |
| `internal/db.py` | 把 `_apply_sqlite_pragmas` 提到模块级，并以 `apply_sqlite_pragmas` 导出（原私有名保留，复杂度告警与基线一致） |
| `migrations/env.py` | 迁移引擎是**独立**引擎，之前没挂 pragma（`busy_timeout` 为 0，抢锁即刻失败）；现在按方言挂上同一套 `apply_sqlite_pragmas` |
| `scripts/runtime_db_isolation.py`（新） | 给每个 `IsolatedAsyncioTestCase` 包一层 `asyncTearDown`，测试结束即 `drain_catalog_refresh_tasks()`；`PoolAwareResult` 在套件结束时报告残留连接 |
| `scripts/test_provider_runtime.py` | 接入上面的隔离层；套件结束若有连接未归还则失败（逐条“瞬时占用”只提示，不误报） |
| `backend/runtime_tests/test_database_isolation.py`（新） | 5 项回归：drain 等待在飞任务、drain 不吞刷新自身异常、同连接只调度一次、pragma 助手对裸连接生效、迁移引擎确实挂了 pragma |

**验证**（0.13.5 venv，SQLite）：

| 命令 | 结果 |
| --- | --- |
| `test_provider_runtime.py` 连续 5 轮 | 每轮 exit 1 仅因 ffmpeg 缺失；`database is locked` **0**、残留连接 **0**、录像之外失败 **0**；用例数 454 |
| 同上，`DATABASE_SQLITE_PRAGMA_BUSY_TIMEOUT=0` 连续 6 轮 | `database is locked` **0** |
| 去掉录像模块后连续 5 轮（425→430 项） | **全绿**，`leftover=0` |
| `run_unit_tests --layer checks` / `--layer runtime` | 77 / 0，0 失败 |
| `test_resource_lifecycle.py` | 43 通过，exit 0 |
| `ruff` | 8 个改动文件对 `origin/main` 基线**无新增告警** |

`test_recordings.py` 的 16 项失败仍是本机无 `ffmpeg`/`ffprobe`（`authorize` 先 503），CI 镜像自带，未安装系统软件。
