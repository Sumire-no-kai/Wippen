# 阶段 2 的消息与事件日志

内核持有当前会话。适配层接收同一份会话快照，为本轮编码一次请求，绑定计数、压缩和生成。日志追加记录已发生的事。界面、统计和将来的恢复逻辑都可以使用这份记录。

## 从阶段 1 的 scores.csv 日志看字段

核对了 Anthropic Messages 和 OpenAI Responses 各一份 v0 运行日志。两份日志都是两次模型调用，中间读取一次 `scores.csv`。下表写的是实际观察到的字段和类型，省略了日志中的原文值。

| v0 事件和顺序 | 内核要用的数据 | 协议需要续接的数据 | v1 日志保留的事实 |
|---|---|---|---|
| 1 · `session.started` | 用户任务、预算、工作目录 | 稳定指令、工具定义、模型和请求选项 | 同一会话的输入和生效配置 |
| 2、7 · `turn.started` | 轮次、本轮是否可以调工具 | 本轮工具选择、必要时追加收尾提示 | 轮次和工具许可 |
| 3 · `model.finished` | `read_file` 的调用 ID、名称、参数 | Anthropic 的 `tool_use` 块，或 Responses 的 `function_call` 项 | 同一个 `message` 内的通用调用和原生数据，外层记录结束状态和用量 |
| 4、5 · `tool.started` / `tool.finished` | 文件页正文和错误状态，通过调用 ID 对上 | Messages 的 `tool_result` 或 Responses 的 `function_call_output` 由适配层生成 | 实际参数、状态、执行耗时和结果 |
| 6、9 · `turn.finished` | 轮次耗时用于诊断 | — | 生成、工具、上下文 API、本地 harness 时间和首输出时间 |
| 8 · `model.finished` | 可见答复 | Anthropic 的 `thinking`、`text` 块，或 Responses 的 `message` 项 | 可见答复、原生项、结束状态和用量 |
| 10 · `session.finished` | 最终答复、停止原因、已知总 token | — | 会话结果 |

这两份早期样本还没有独立的计数记录。现在每次准入写 `context.checked`，实际发起生成前写 `model.started`。这样可以分清「已把一轮排进循环」「已向模型发起调用」和「已收到可用结果」。

## 内核消息

| 类型 | 结构与用途 |
|---|---|
| `UserMessage` | `text` 与 `kind`。初始任务和交互会话里的后续消息是 `input`，压缩后生成的任务提醒是 `compaction_resume`，最后一轮的收尾提示是 `final_turn` |
| `AssistantMessage` | 可见 `text`、零个或多个 `calls`、按原顺序的 `native` 项。内核只读取正文和调用；适配层检查 `native.protocol` 再续接 |
| `ToolMessage` | 按调用顺序收集一整批 `results`。每项有调用 ID、正文和错误标志 |
| `Conversation` | 初始任务、当前窗口的有序消息、可选的协议原生 `checkpoint`。成功压缩会返回新的窗口，旧事件仍在 JSONL |

例如用户问平均分时，内核只需看到 `ToolCall("call_read", "read_file", {"path": "scores.csv"})`。结果回到不同协议时，Anthropic 用 `tool_use_id`，Responses 用 `call_id`，Chat Completions 用 `tool_call_id`。签名思考块、加密 reasoning 项和 Chat Completions 返回的 `reasoning_content` 交回发出它们的协议。跨协议使用原生数据会在发请求前报错。

Anthropic 的 checkpoint 包含签名摘要，当前窗口仍保留最新的完整工具批次和任务提醒。Responses 的 checkpoint 包含 API 返回的整个输入窗口，新的消息在其后追加。压缩与继续发送都使用同一个适配层的编码路径。压缩后先重计数，将原生用量加入累计预算，再进行下一次生成。

## v1 事件

外层字段为 `version: 1`、`session_id`、`sequence`、`event`、UTC `time` 和 `data`。同一轮生成的开始和结束以 `session_id` 与 `turn` 对齐；工具加上 `call_id`。所有时间段以纳秒计。

| 事件 | 数据与含义 |
|---|---|
| `session.started` | `task`、工作目录、协议、平台预设、模型、稳定指令、工具和预算。初始 `UserMessage` 由 `task` 恢复。交互会话的 `task` 为 `null`，另记 `interactive: true`。`configuration` 记录设置来源、API origin、扩展目录和各 MCP 服务器的名称、来源、传输与启动资格。`workspace_roots` 按主目录和附加目录的顺序记录 `path`、`load_config` 与 `read_only` |
| `user.message` | 只在交互会话里出现：`turn`（这条消息开始的轮次）和 `text`。`text` 是实际发给模型的内容，展开 `@` 引用和自定义命令之后；和输入不同时另记 `typed`。每条消息开始一次运行 |
| `workspace.directory_added` | 会话中途成功添加目录后记录 `root` 和追加到对话的 `message`。日志回放可以恢复新增路径和当时告诉模型的消息 |
| `turn.started` | `turn`、`allow_tools`。只表示进入一轮 |
| `context.checked` | 计数条件、来源、有效输入量、输出预留和准入结果。Chat Completions 在兼容接口上无通用前置计数，记录 `status: "unavailable"`、`input_tokens: null`。提供方本身执行窗口限制 |
| `context.compacted` | 触发原因、摘要覆盖轮次、前后计数、用量和耗时。成功响应附 `window`，其中 `checkpoint` 带协议和原生项，`messages` 是剩下的统一消息。是否实际生成可结合之后的 `model.started` 判定。交互会话里 `/compact` 写的这条 `trigger` 为 `user`，另记 `kept_messages`；它不在任何一次运行里，所以它的 `tokens` 不包含在 `reply.finished` 里 |
| `model.started` | `turn`。在发起生成前已写入，进程中断时仍能定位这次尝试 |
| `model.finished` | 原协议 `stop_reason`、内核 `normalized_stop_reason`、原始 `usage`、已知 token、耗时和 `message`。流未完成时 `message` 为 `null`，已收到的可见文字在 `partial_text` |
| `tool.started` / `tool.finished` | ID、名称、参数；结束时写 `completed`、`interrupted` 或 `skipped`，并记录结果、错误和实际发生的耗时 |
| `tool.loaded` | `turn`、按声明顺序持久化的 `definitions`。同批所有 `tool.finished` 之后才会记录，续接时从这个位置追加原生工具声明。`session.started.tools` 保留首轮原生工具列表，`tool_loading: "inline"` 表示已启用延迟加载 |
| `todo.updated` | 会话待办工具接受的新清单 `items`。每项含 `text` 和 `status`，日志追加记录完整清单，空清单表示清空 |
| `mcp.server` | 服务器名、传输和状态。连接事件有 `starting`、`ready`、`failed`，请求失败用 `request_failed`，结束用 `exited` 或 `exit_failed` |
| `tool.approval` | 副作用工具通过校验之后、执行之前写入。含 `turn`、`call_id`、`approved` 和 `by`，来源是 `--yes`、`user` 或默认拒绝的 `policy` |
| `subagent.linked` | 父会话记录 `turn`、`call_id`、`child_session_id` 和已报告的 `tokens`（未知为 `null`） |
| `turn.finished` | `total_ns = model_ns + tool_ns + context_ns + harness_ns`，其中 `context_ns = count_ns + compact_ns` |
| `reply.finished` | 只在交互会话里出现：一条消息运行结束时的答复、停止原因和这次的 token。中断落在循环处理范围之外时，`answer` 和 `tokens` 为 `null`，这条消息不进入对话 |
| `session.finished` | 最终答复、停止原因和已知累计 token。由命令行写在会话末尾：非交互模式只有一次运行；交互会话的停止原因是 `exit`，token 是整个会话的累计 |
| `session.resumed` | 只在恢复会话时出现：`after_sequence`（恢复时读到的最后一条记录）和这次进程生效的配置，字段同 `session.started`。它写在原来的日志末尾，所以 `session.finished` 之后还可能有记录 |

正常完成的 `scores.csv` 会话有两条 `model.started`、两条 `model.finished`，以及一组成对的工具记录。若在模型流中取消，当前一轮会保留已显示的文本、空的完整消息和 `cancelled`，本轮未完成的调用不会派发。若在一批工具中取消，已开始的调用写为 `interrupted`，后续写为 `skipped`。

`configuration` 是 v1 的可选新增字段。API origin 只保留协议、主机和端口。MCP 定义的命令、参数和完整 URL 留在本地配置中，日志的 `eligible` 表示配置通过启动审批门槛。有效模型、预算和请求选项仍使用原有字段。

`mcp.server` 是可选的 v1 事件，连接时态在 `session.started` 后写入，`ready` 还带协商后的协议版本和发现的工具数量。失败时只记录分类后的 `reason`。stdio 服务在本地主动关闭前断开时，记为 `exit_failed`，理由为 `connection_closed`。每个 MCP 工具请求仍有独立的工具审批和结果事件。MCP 清理事件在模型运行结束后、`session.finished` 之前写入。

v0 日志保留原文件和版本号。v0 的 `model.finished.data.text`、`calls` 和 `continuation` 在 v1 合为 `message`。非交互命令的最终 JSON 保持原接口。读取历史日志时按记录版本选择字段；会话恢复和分叉的读取器计划在阶段 4 接入。

子会话的 `session.started` 增加 `parent_session_id`、`parent_turn` 和 `parent_call_id`。主会话的累计 token 包含已报告的子会话用量，未知或中断时尚未报告的调用仍保留在子日志中。

启用 MCP 延迟加载的会话追加 `tool.loaded`，日志版本继续使用 v1。压缩后的活跃窗口用 `context.compacted.data.window.restored_tools` 记录保留下来的定义。Responses 重发这些定义，Anthropic 从原样保留的签名摘要续接。保留的工具批次可以带 `loaded_tools`，表示结果全部交回后才添加的定义。

## 交互会话怎样续接

交互会话里，每条消息都在同一份 `Conversation` 上开始一次运行，轮次编号接着上一次往下数，所以同一个日志里 `turn` 不重复。`max_turns` 和 `token_budget` 按每条消息计算。

下一次请求的开头必须正好是上一次请求加上它的响应，所以续接前对话要满足两条：

- **最后一轮的收尾提示留在对话里。** 到轮次上限时，适配层在请求末尾追加收尾提示。拿到响应后，内核把这条提示作为 `UserMessage(kind="final_turn")` 放在响应前面，三个适配层按发出时的角色编码它（Anthropic 是 `system`，Responses 是 `developer`，Chat Completions 是 `user`）。
- **每个工具调用都有结果。** 一批工具里被中断的调用记为 `Run cancelled during tool execution.`，没轮到执行的记为 `Run cancelled before execution.`；因为预算或轮次上限没执行的调用，记为 `Tool skipped: <停止原因>.`。这些结果都作为错误结果放进对话，协议才接受下一条消息。

## 恢复会话

`wippen --continue`、`wippen --resume` 和 `/resume` 从日志重建对话，再接着写同一个日志。重建按循环修改对话的位置逐步还原（`wippen/sessions.py`）：

- `user.message` 追加一条输入；`model.finished` 的 `message` 追加回复，若这一轮 `allow_tools` 为假，先补上 `final_turn` 收尾提示；
- 这一轮的 `tool.finished` 按原调用的顺序组成一批结果，连同 `tool.loaded` 的定义在 `turn.finished` 时加入；
- `context.compacted` 成功时，用 `window` 里的 checkpoint、消息和恢复的工具定义替换当前窗口；
- `reply.finished` 的 `answer` 和 `tokens` 都为 `null` 时，退回这条消息之前的对话；日志停在一条消息中途时同样处理；
- `workspace.directory_added` 把告诉模型的那条消息加进对话，第一条输入之前的先排着，和第一条输入一起开始对话；它的目录在恢复时重新加入工作区；
- 最后一条 `todo.updated` 是恢复后的待办清单；
- `trigger` 为 `user` 的 `context.compacted` 的 `tokens` 计入会话累计，因为 `/compact` 不属于任何一次运行。

只有和原会话的工作目录、协议、平台预设、模型、稳定指令、工具定义和收尾提示都相同，才允许恢复，否则下一次请求的开头会变。日志最后一行不完整、记录序号不连续、有工具调用缺结果时，拒绝恢复并说明原因。

每个会话日志在写入期间持有排他锁（`flock`），所以同一个会话同一时间只有一个写入者；另一个进程正在写的会话不会出现在列表里，强行恢复会报错。重新打开时还会核对文件长度，和读取时不同就拒绝。子会话（`session.started` 带 `parent_session_id`）不出现在列表里。

## Chat Completions 的兼容范围

首批预设为 DeepSeek 和 Kimi。预设提供官方地址、独立的凭据变量和已核实模型的输入能力。调用方显式给出支持流式工具调用的模型 ID 和窗口大小。运行中的每次工具续接必须有本轮实际用量；如果服务未报总量，记 `usage_unavailable`，停止派发待执行调用。已知 token 仍计入任务总量。兼容端点需要支持 `tool_choice: "none"`，最后一轮因此仍能带上原工具定义。Z.ai Chat Completions 的公开文档只列 `auto`，也没有写 `stream_options` 和流式用量出现在哪里，所以本批只加入满足当前接口的两个预设，GLM 等它补上文档再加。两家报用量的位置不同：DeepSeek 把 `usage` 放在带结束原因的最后一个内容块上，不另发用量块；Kimi 另发一个 `choices` 为空的用量块。适配层两种都接受，各有测试。Kimi 的 Chat Completions 参数参考明确列出 `tool_choice: "none"`；带工具定义的最后一轮仍待真实调用核实。协议文档核对于 2026-12-01。[DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [DeepSeek 思考模式续接](https://api-docs.deepseek.com/guides/thinking_mode/) · [Kimi Chat Completions](https://platform.kimi.ai/docs/api/chat) · [Z.ai Chat Completions](https://docs.z.ai/api-reference/llm/chat-completion)

输入能力按准确的模型 ID 声明。自定义端点和未列出的模型保持未知，由实际端点判定。下表描述供应商 API 的输入路径，附件读取和上传仍由附件任务实现。

| 预设 | 模型 | 图片 | PDF |
|---|---|---|---|
| DeepSeek | `deepseek-flash` | JPEG、PNG、GIF、WebP。每边最多 8192 像素，同一请求含至少 15 张图片时为 4096 像素 | 先解析上传，再以 `file_id` 引用 |
| DeepSeek | `deepseek-v4-pro` | 端点文档列为纯文本模型 | 无模型文件输入 |
| Kimi | `kimi-k3.1-pro`、`kimi-k3.1-pro-highspeed`、`kimi-k3` | 支持内联图片。视觉文档建议分辨率不超过 4096×2160，未把它列为硬上限 | 用 `file-extract` 获取提取的文本，再作为文本随请求发送 |

2026-12-01 查阅。[DeepSeek 模型列表](https://api-docs.deepseek.com/api/list-models/) · [DeepSeek 视觉](https://api-docs.deepseek.com/guides/vision/) · [DeepSeek 文档解析](https://api-docs.deepseek.com/guides/document_parsing/) · [Kimi 模型列表](https://platform.kimi.ai/docs/models) · [Kimi 视觉](https://platform.kimi.ai/docs/guide/use-kimi-vision-model) · [Kimi 文档提取](https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa)

## 验证

2026-12-01，用同一个 `scores.csv` 任务在 Anthropic 与 OpenAI 官方 API 各跑了普通续接和手动压缩续接。四次都调用了文件读取，得到带 `ORCHID` 约束的 **78.75**，并生成 v1 日志。两个压缩组都记录了本协议的 checkpoint。

Chat Completions 用 OpenAI SDK 的模拟 HTTP 传输测试，覆盖完整读文件链路、分片参数、前缀和 reasoning 续接、用量、取消、异常输入和平台配置。另用本地 HTTP 服务启动实际非交互进程，完成了同一个 `scores.csv` 任务并核对两次模型调用和工具回传。DeepSeek 和 Kimi 的真实服务调用仍待配置各自凭据后验证。

## 附件与内容块提案

本节待作者确认。当前实现仍使用上面定义的 v1 格式。

### 消息与事件

`UserMessage` 和每条 `ToolResult` 都可以增加有序的 `content_blocks`。文本块含 `type: "text"` 和 `text`。图片和 PDF 块分别用 `type: "image"` 和 `type: "pdf"`，记录 `media_type`、字节数 `size_bytes` 和小写十六进制 `sha256`。可选的 `name` 只保留文件名，用于需要文件名的编码。适配层按列表顺序编码；工具结果仍保留原调用 ID 和错误标志。

下面是同一段会话中一条用户消息和一条工具结束事件的消息部分，哈希和大小为示例。

```json
{
  "role": "user",
  "kind": "input",
  "text": "对照截图检查报告",
  "content_blocks": [
    {"type": "text", "text": "对照截图检查报告"},
    {"type": "image", "media_type": "image/png", "size_bytes": 1200, "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    {"type": "pdf", "media_type": "application/pdf", "size_bytes": 3800, "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "report.pdf"}
  ]
}
```

```json
{
  "call_id": "call_preview",
  "status": "completed",
  "text": "已生成第 2 页预览",
  "is_error": false,
  "content_blocks": [
    {"type": "text", "text": "已生成第 2 页预览"},
    {"type": "image", "media_type": "image/png", "size_bytes": 2400, "sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"}
  ]
}
```

建议保留 `version: 1`。当前 `text`、`task`、`call_id` 和 `is_error` 字段继续可读；`content_blocks` 中的文本按顺序拼接为同样的可见正文。非交互入口把初始任务的块记入 `session.started.data.task_blocks`；交互入口的 `task` 仍为 `null`，每次输入把块记在对应的 `user.message.data.content_blocks`。压缩窗口中的消息也使用同样的块结构；`tool.finished.data.content_blocks` 只给实际产生内容的调用写入。两个可选字段缺失时使用原文本路径，纯文本会话继续输出既有 v1 形状。v1 的旧阅读器可继续展示文本。将来宣称精确回放的读取器必须识别内容块，遇到未知块类型、缺失文件或校验失败时在发请求前报错。

### 附件存档与回放

附件选定后读取一次。发送前若要缩小或转换，先完成转换，再保存最终发出的二进制字节。每份日志旁的 `<session_id>.attachments/sha256/<sha256>` 存一份这样的原始字节，同一会话内按内容去重。目录和文件只允许当前用户访问。写入临时文件后原子提交，再追加引用该文件的事件。回放从会话存档读取、核对长度和 SHA-256，确认后按 MIME 类型重新编码。把日志和附件目录一起保留或移动。用户文件后来被重命名、修改或删除，都不改变回放的数据。

Wippen 增加的内容块只引用上述存档。由提供方生成的签名、加密 reasoning 和压缩 checkpoint 继续按既有规则原样保留。尤其是 Responses 的压缩窗口可能原样带回包含内联附件的输入，日志中的原生 checkpoint 因而可能重复携带这部分字节。不要为了减少日志体积重写原生项。

### 适配层编码

以下是请求格式依据，查阅于 2026-12-01。支持的 MIME 类型和大小以运行所选模型及端点的声明为准。

| 协议 | 用户消息 | 工具结果 |
|---|---|---|
| Anthropic Messages | `text`、base64 `image` 和 PDF `document` 块按顺序放入 user content，`source` 带 MIME 和 base64 字符串 | 块留在带 `tool_use_id` 和 `is_error` 的 `tool_result.content` 中，工具结果先于同条 user 消息里的其他块。[图片](https://platform.claude.com/docs/en/build-with-claude/vision) · [PDF](https://platform.claude.com/docs/en/build-with-claude/pdf-support) · [工具结果](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) |
| OpenAI Responses | 用 `input_text`、内联 data URL 的 `input_image`、带文件名和 data URL 的 `input_file`，放入 user message 的 `content` | 保留 `call_id`。有媒体时，`function_call_output.output` 可放相同种类的输入块。纯文本和错误仍走现有字符串编码；带媒体的错误要明确在文本块保留错误标识。[图片](https://developers.openai.com/api/docs/guides/images-vision) · [文件](https://developers.openai.com/api/docs/guides/file-inputs) · [工具结果](https://developers.openai.com/api/docs/guides/function-calling#formatting-results) |
| Chat Completions | 兼容格式的 user content 可用 `text` 和 `image_url`。通用规范有 PDF `file` 块，但兼容端点可另有要求。DeepSeek 的文档解析要先上传取得 `file_id`，Kimi 的 PDF 流程先提取文本 | 通用 `role: "tool"` 只支持文本。可为已核实的 DeepSeek 视觉模型使用其图片块扩展。其他端点返回带调用 ID 的错误结果，说明哪些媒体无法交给模型，并保留可用文字。工具产出的附件仍留作日志证据。[Chat Completions schema](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [DeepSeek chat](https://api-docs.deepseek.com/api/create-chat-completion/) · [DeepSeek 文档解析](https://api-docs.deepseek.com/guides/document_parsing/) · [Kimi chat](https://platform.kimi.ai/docs/api/chat) · [Kimi 文档提取](https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa) |

已知模型无法直接使用 PDF 时，遵守计划中的用户确认流程，得到同意后才把提取文本加入对话。供应商上传会产生独立的远端文件，提案的首个实现可先采用内联附件加已确认的文本提取。依赖上传的路径需要另行验证文件 ID 生命周期和回放策略，再启用。

实现验收以模拟传输为主。给三个适配层各造一条文本加图片的输入，核对编码和第 N+1 次请求的完整旧前缀。另覆盖 v1 纯文本形状、用户文件变化后按存档回放、存档丢失或篡改后的显式错误，以及不支持媒体的工具结果仍能按调用 ID 闭合。
