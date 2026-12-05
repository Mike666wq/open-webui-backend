# 标记会话的写入兼容与回填前提

本文说明消息行（`chat_message`）成为唯一权威之后，**旧前端**对已标记会话的写入会发生什么，以及启用回填必须满足的先后顺序。配合后端 `POST /api/v1/chats/{id}` 的 `message_delta` 使用。

## 一、机制回顾

- 会话被 `messages_normalized_at` 标记后，`chat_message` 行是该会话消息的唯一权威；`chat.chat.history` 只作历史遗留，不再被读取或信任。
- 标记会话上的**整块 history 写入会被明确拒绝**：`Chats.update_chat_by_id` 在写入任何字段之前返回 `409`，`detail.code = "chat_history_not_writable"`，`title`/`models` 等也不会被半写入（见 `test_marked_whole_chat_submit_is_refused_without_writes`、`test_marked_chat_rejects_whole_history_save`）。旧版行为是「返回 200 但内容被丢弃」，现已改为可识别错误，避免调用方误以为保存成功。
- 一个 delta 里**任何**一条实际请求的改动被拒绝（快照过期、他人消息、仍在生成、父消息非法/缺失、角色非法、指针不存在或无法清空），整批返回 `409`，`detail.code = "chat_message_delta_not_applied"`，`detail.skipped` 逐条给出原因（`conflict` / `foreign_message` / `still_generating` / `stale` / `missing_parent` / `invalid_parent` / `invalid_role` / `unknown_current_id` / `cannot_clear`）。**整批回滚**：这次请求的消息改动、`title`、`variables` 都不会落库。真正的 no-op（重复提交已生效的内容、指针指向当前值、空 delta）仍是 `200`。
- `currentId` 省略与显式 `null` 语义不同：省略表示「不动指针」；显式 `null` 只在树为空时可表示，非空树会被拒绝（`cannot_clear`），不会假装清空。
- `GET /api/v1/chats/{id}`、`POST /api/v1/chats/{id}` 与 `/new` 的响应都带可空 `messages_normalized_at`，客户端据此判断该会话是否行权威；读取不会触发任何回填，共享快照响应不带该字段。
- 同一请求携带的非消息键（`models`/`params`/`files`/`tags`/`title`）与 delta 写入**同一事务**：delta 被拒绝时元数据不会单独落库。
- 只有固定键集合 `MARKED_PATCH_KEYS` 走原地 JSON 补丁（`json_set` / `jsonb_set`，PostgreSQL 的路径是有类型的 `text[]` 绑定参数）；其它键回退到旧的合并路径，不会进入 SQL 文本。
- 同批多条重新挂父时，按**最终**父链整体校验：合法的批量移动不会被误拒，只有合起来才成环的移动会被拒绝（`invalid_parent`，整批回滚）。
- 显式变更走 `message_delta`：只应用点名的消息、点名的字段，`childrenIds` 由 `parentId` 链现算，已删除的消息不会被陈旧快照复活，仍在生成（`done: false`）的助手消息只有 `done: true` 的补写才放行。

因此：

| 会话状态 | 旧前端（整块 history） | 新前端（`message_delta`） |
| --- | --- | --- |
| 未标记 | 正常保存 | 正常保存（后端翻译成历史合并） |
| 已标记 | **409 `chat_history_not_writable`，无任何写入** | 正常保存 |

新前端据此判断是否使用 delta：`GET /api/config` 的 `features.chat_message_delta` 必须为字面 `true`（`supportsChatMessageDelta` 用 `=== true` 比较）。该字段是**能力声明**，置位不触发任何回填或数据迁移；本仓库的验证脚本会在声明后断言 `chat` 表未被创建/改写。

**这是回填才会触发的潜在回归，不是当前线上问题**：全仓没有任何生产代码会置 `messages_normalized_at`，只有手动脚本 `scripts/backfill_chat_messages.py` 和基准开关 `BENCH_NORMALIZE_CHATS` 会。复核命令（仓库内，无需外部夹具）：

```sh
.venv/bin/python scripts/verify_chat_write_compat.py          # SQLite
.venv/bin/python scripts/verify_chat_write_compat.py --postgres
```

脚本走真实 HTTP 入口：声明能力、确认未触发回填、标记会话整块保存得到 409 且无写入、`message_delta` 仍生效、未标记会话仍接受整块保存，并逐键比对元数据补丁与旧合并路径的存储结果。

## 二、旧前端会被拒绝的具体操作

对已标记会话，以下操作在旧前端上会收到 **409 `chat_history_not_writable`**（不再静默丢写，界面应提示保存失败）：

1. 用户消息编辑、助手消息编辑（`Messages.svelte` → `updateChat`）
2. 评分、标签、保存（`rateMessage` / `saveMessage`）
3. Save As Copy 生成的分支
4. 实时语音插叙（`Chat.svelte` → `addVoiceMessage` 的稀疏 patch）
5. 分支切换（`showMessage` 的 `currentId` 保存）
6. 普通发送后的整块回写、重试/继续/合并后的整块回写

新前端已把这些路径全部改成显式 delta，因此**新前端不受影响**。

## 三、启用回填的前提条件（必须按顺序）

1. **先发布后端**（含 `message_delta` 与 `features.chat_message_delta: true` 的版本）。旧前端对标记会话会收到 409，此时**不要**跑回填。
2. **再发布前端**（`updateChatMessageDelta` + `chat-message-delta` 规划器）。发版后确认线上客户端都在发 `message_delta`：
   - 观察 `POST /api/v1/chats/{id}` 的请求体是否带 `message_delta`；
   - 或临时在 `Chats.apply_message_delta_by_id` 打点统计。
3. **最后才回填**（`scripts/backfill_chat_messages.py`）。回填把 `messages_normalized_at` 置上，从那一刻起整块 history 写入对该会话永久失效。
4. 回填期间及之后**保留一份回滚路径**：若发现仍有用量很大的旧客户端在写，可停止回填；已标记的会话无法通过"取消标记"安全回退（行与 blob 可能已分叉），只能前滚。

不满足第 2 步就跑回填 = 对仍在用旧前端的用户静默丢写。

## 四、前端的降级策略（已实现）

`src/lib/utils/chat-message-delta.ts` 的 `planHistoryWrite` 把一次整块保存分成三类：

- `delta`：所有差异都是字段编辑、真正的新消息或指针移动 → 只发这些，绝不发快照。
- `skip`：除了服务端自己拥有的内容（仍在生成的行、占位符）之外没有变化 → 不发请求。
- `legacy`：快照里有 delta 表达不了的东西（删除，或还没有基线）→ 保留旧的整块写入。普通会话因此照旧保存；标记会话会被服务端忽略，代码里 `console.warn` 明确记录这个缺口，不假装已保存。

删除是唯一稳定的 `legacy` 来源，而它由 `DELETE /chats/{id}/messages/{message_id}` 自己完成；`Messages.svelte` 记录 `externalRemovals`，所以删除之后的保存仍走 delta，不会退化成整块写入。

## 五、当前已知的剩余缺口

- **旧客户端 + 已标记会话**：整块写入被忽略，无服务端补救。这是刻意的取舍（不猜意图地扩大写入），需要靠上线顺序避免。
- **`base_updated_at` 未接线**：后端支持，前端暂未发送。语义是"读取时看到的 `updated_at`"，用于跳过在快照之后被改过的行。要启用需要把 `chat.updated_at` 一路传到 `<Messages>`，属于后续小改动。
- **多端并发编辑同一消息**：后写覆盖先写（字段级），没有冲突提示。行锁保证不撕裂，但语义是 last-write-wins。
- **`params`/`files` 等聊天级键**：仍走 `chat` 字段（`update_chat_by_id` 的普通键补丁），与 delta 同请求发送。

## 六、验证

- 后端：`tests/test_chat_marked_message_delta.py`（16 项）——含真实 `TestClient` 的 `POST /api/v1/chats/{id}`，用**手写复刻**的五种 UI 请求形状（用户编辑、助手编辑带 `originalContent`、评分、Save As Copy、语音插叙改父节点）逐条验证，断言行值、`childrenIds`、`currentId` 与 blob 未变。这些请求体是手写的，不是从 `chat-message-delta.ts` 生成的。
- 端到端：`delta-contract-probe.py` 直接运行前端 `chat-message-delta.ts` 的真实函数导出请求体，再喂给后端真实路由，覆盖 `files` 清空（前端 `undefined` → `null`）、`planHistoryWrite` 的 `skip`/`legacy` 分支。
- 前端：`src/lib/utils/chat-message-delta.test.ts`（18 项）——字段级 diff、`undefined` → `null` 的清除语义、插入载荷的树边、仍在生成的消息既不更新也不插入、删除的 legacy 回退与 `removalsAppliedExternally` 例外。
