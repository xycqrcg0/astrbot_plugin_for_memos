# astrbot_plugin_for_memos

一个 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 插件，用于与自托管的 [Memos](https://usememos.com/) 实例交互，主要侧重日记/随笔记录场景。

## 功能特性

- **📝 日记记录** — 通过 `/m` 命令快速将内容写入 Memos，支持图文
- **🏷️ AI 自动标签** — 接入 LLM 根据日记内容自动分析并生成情感/兴趣标签
- **🤖 AI 评论互动** — Bot 账号自动对每条日记生成 AI 评论和表情反应 (Reaction)
- **🖼️ 图片支持** — 支持图片随日记上传（S3 兼容对象存储 或 Memos 直接附件）
- **💬 评论回复** — 引用之前的 `/m` 消息可在对应 Memo 下追加评论（不嵌套，同级铺展）
- **🧠 Memos 知识库** — 在 LLM 生成普通回复时，自动检索相关的历史 Memos 随笔并注入上下文
- **📋 Memo ID 返回** — 写入 Memos 后返回 `memo_id`，便于上下文管理与引用

## 配置说明

在 AstrBot 管理面板或 `_collapse_schema.json` 中配置以下参数：

### `memos_config` — Memos 连接配置

| 参数 | 类型 | 说明 |
|------|------|------|
| `addr` | `string` | Memos API 地址，格式如 `https://memos.example.com/api/v1` |
| `user_token` | `string` | 用户账号的 API Token（用于创建 Memo） |
| `bot_token` | `string` | Bot 账号的 API Token（用于生成评论和 Reaction） |
| `record_ttl_days` | `int` | 消息关联记录保留天数，超期自动清理，默认 `7` |

> **提示**：`user_token` 和 `bot_token` 均需配置插件才能启用，缺少任一则会禁用绑定功能。

### `llm` — LLM 配置

| 参数 | 类型 | 说明 |
|------|------|------|
| `model` | `string` | 用于生成标签的 LLM 模型 ID（可选，默认使用当前会话模型） |
| `tag_prompt` | `string` | 自定义标签生成提示词（可选，有内置默认模板） |
| `bot_comment_persona_id` | `string` | Bot 评论使用的人格 ID（可选，需先在 AstrBot 中配置人格） |
| `bot_comment_model` | `string` | 用于 Bot 评论的 LLM 模型 ID（可选，默认使用当前会话模型） |

### `storage` — 对象存储配置（可选）

配置 S3 兼容的对象存储（如 Cloudflare R2、MinIO 等）用于上传图片。若不配置，图片将通过 Memos API 直接以附件形式上传。

| 参数 | 类型 | 说明 |
|------|------|------|
| `endpoint` | `string` | 对象存储端点地址 |
| `access_key` | `string` | 访问密钥 |
| `secret_key` | `string` | 秘密密钥 |
| `bucket` | `string` | 存储桶名称 |
| `region` | `string` | 地域（可选，默认 `auto`） |
| `key_prefix` | `string` | 对象 key 前缀（可选） |
| `public_base_url` | `string` | 公开访问的基础 URL（可选，若不填则使用 endpoint+bucket 拼接） |

### `knowledge_base` — Memos 知识库配置（可选）

启用后，当用户与 Bot 进行普通对话时，插件会根据用户消息内容通过 Memos API 搜索历史随笔，将相关笔记作为知识注入 LLM 上下文。

| 参数 | 类型 | 说明 |
|------|------|------|
| `enable` | `bool` | 是否启用 Memos 知识库注入 |
| `top_k` | `int` | 注入的最大 Memos 条数（默认 `5`） |
| `max_chars` | `int` | 注入上下文的最大字符数（默认 `2000`） |
| `self_recent_limit` | `int` | 搜索结果不足时补充最近 Memos 的条数，`0` 表示不补充（默认 `0`） |
| `min_query_len` | `int` | 触发 Memos 搜索的最小用户消息长度（默认 `3`） |

## 使用方法

### 基本用法

发送 `/m` 命令后跟日记内容：

```
/m 今天天气真好，去了公园散步，心情很愉快。
```

### 带图片的日记

直接发送带图片的消息，使用 `/m` 命令前缀：

```
/m 今天尝试了一道新菜式
```

### 追加评论

回复/引用自己之前发过的 `/m` 消息，即可在原 Memo 下追加评论（不会嵌套，同级铺展）：

```
/m 补充一下，那道菜的味道其实很不错！
```

> 引用后插件会自动找到关联的 Memo，将当前内容作为评论提交。

### 通过 memo_id 追加评论

使用 `/mm` 命令直接指定 memo_id 对笔记追加评论，无需引用消息：

```
/mm memos/123 这条笔记很有意思
```

`memo_id` 支持以下格式：
- `memos/123`（标准格式，推荐）
- `123`（纯数字，自动补全为 `memos/123`）
- `memo_id: memos/123`（复制 Bot 返回的 `memo_id:` 文本时的格式）

> 适合无法引用消息（如跨会话、消息已过期）或直接对指定笔记回复的场景。Bot 会同样生成 AI 评论和表情 Reaction。

### 自动回复

创建或评论 Memo 后，Bot 会自动：
1. 根据日记内容生成一句评论回复  
2. 可选添加一个表情 Reaction（👍👎❤️🎉等）
3. 如果配置了标签生成，自动打上情感/兴趣标签
4. 返回 `memo_id`（如 `memos/123`），可用于后续引用和管理

### Memos 知识库

启用 `knowledge_base` 配置后，当用户与 Bot 进行**普通对话**时（非 `/m` 命令），插件会：

1. 根据用户消息内容，通过 Memos API 的关键词搜索查找相关历史随笔
2. 如果搜索结果不足且配置了 `self_recent_limit`，补充最近的随笔
3. 将相关随笔格式化后作为临时上下文注入 LLM 请求

这样 Bot 在回复普通消息时就能参考用户过去写过的日记/随笔，实现个性化的上下文感知。注入的内容标记为临时（`mark_as_temp`），不会被持久化到对话历史中。

## 工作原理

```
用户发送 /m xxx ──▶ AstrBot ──▶ Memos API（创建/评论 Memo）
                            │
                            ├──▶ LLM（生成标签、Bot 评论）
                            │
                            └──▶ 对象存储（可选，上传图片后注入 Markdown）
```

- **记录关联**：插件的命令消息 ID 与 Memo ID 通过 AstrBot 的 KV 存储进行持久化关联，支持超期自动清理。
- **Bot 双账号**：使用 `user_token` 完成用户侧操作（创建/评论 Memo），使用 `bot_token` 完成 Bot 侧操作（AI 评论、Reaction），相互独立。
- **图片处理**：当配置了对象存储时，图片会上传到对象存储并转为 Markdown 图片链接嵌入内容；未配置时通过 Memos API 直接上传附件。

本项目基于 [MIT 许可证](LICENSE) 开源。  
