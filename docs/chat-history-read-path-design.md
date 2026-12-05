# 正常聊天路径：避免重复整表重建历史（设计稿）

状态：**设计，未实施**。等附件/写合同隔离分支合入后再动。
测量环境：临时 SQLite，标记会话，500 条消息，`--runs` 预热后 p50，本机。

## 实测（还原你的 profile）

| 调用 | p50 | 查询数 |
|---|---|---|
| `get_chat_by_id` | 3.6–3.9 ms | 2 |
| `get_accessible_chat_by_id` | 3.6–4.0 ms | 2 |
| `update_chat_by_id(title only)` | 3.8–4.4 ms | 3 |
| 仅 chat 行（字段 + blob） | 0.41 ms | 1 |
| 仅 marker | 0.26 ms | 1 |
| 仅 `chat_message` 行 → dict（当前实现） | 3.1 ms | 1 |
| 窄列 + 内联 marker 原型 | 0.81 ms | 1 |
| 全列不走 ORM 原型 | 1.91 ms | 1 |

结论：成本几乎全在 `ChatMessage` ORM 实体加载 + `row_to_message` 逐条重建
（3.1 ms 里约 2.3 ms 是 ORM 实例化，0.8 ms 是窄列取数本身）。marker 查询只值
0.26 ms，多出的那 1–2 次查询不是主因，**重建全部行才是**。

一次普通聊天会读三次同一个会话：`preprocess` 一次、路由 `GET` 一次、
`update_chat_by_id` 返回时再一次，每次都整表重建 → 3 × 3.1 ms。

## 方案 A（最小，优先）——同请求内只建一次

不改任何签名、不改 ACL、不改 `update_chat_by_id` 语义：

- `Chats` 增加请求级缓存（与 P1 的 provider 目录缓存同构，放 `request.state`）。
- 键：`(chat_id, chat.updated_at, chat.current_message_id, messages_normalized_at)`。
- 命中即复用已建好的 `history.messages` dict；写入路径 bump `updated_at` 后自然失效。
- 只包裹 `hydrate_normalized_history` 里的「行 → dict」这一步，ACL 判定、字段
  清理、回收过滤（`meta.internal` / archived 的过滤在列表查询里，本就不经过它）
  全部保持原样。

收益：一次请求 3 次重建 → 1 次，`update_chat_by_id` 回到 ~1 ms 量级。

风险：同秒内两次写入且 `updated_at` 相同的极端情况会读到旧快照；因此缓存
**只在单个请求生命周期内有效**，不跨请求，且写入路径主动丢弃该键。

## 方案 B（更彻底，可选）——行查询本身瘦下来

`ChatMessages.get_messages_map_by_chat_id` 改为：

1. 一条 `select` 取列（不走 ORM 实体），列集合 = `EXCLUDED_COLUMNS` 之外的
   全部列 + `ext`；`marker` 用 scalar subquery 内联，省掉第二次查询。
2. 直接按 `DB_TO_JSON_KEY_MAP` 组装 dict，跳过 `ChatMessageModel.model_validate`。

原型数据：窄列 0.81 ms / 全列 1.91 ms，对照当前 3.1 ms。**全列**才是安全的，
因为 `row_to_message` 依赖的字段一个都不能少；窄列原型只作参考，不采用。

风险：`row_to_message` 的语义（列优先覆盖 `ext`、`usage` 合并）必须逐字复刻，
否则就是上一批 `info` 回归的翻版。需要与方案 A 一起做，并用现有 37 项测试 +
兼容夹具守住。

## 不做的事

- 不改 `main.py`、`update_chat_by_id` 及附件相关 helper。
- 不动 ACL 判定与聊天字段清理。
- 不引入跨请求缓存（失效面太大，收益不成比例）。
