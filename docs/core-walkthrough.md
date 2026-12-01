# Wippen 核心代码导读

拿「算出 `scores.csv` 的平均分」走一遍。第一轮，模型请求 `read_file`。Wippen 校验参数、读取文件，把结果和调用 ID 对上。第二轮，模型看到文件内容，给出 **78.75**。在 Anthropic Messages 和 OpenAI Responses 的两轮发送前，Wippen 都先对准备好的请求做 token 计数，确认输入与预留的输出能放进模型窗口。以下按当前 `wippen` 包的实际行为讲解，并记录上下文转换与缓存实验。[样例文件](../prototype/workspace/scores.csv) · [当前架构](architecture.md)

## Agent loop

```mermaid
flowchart LR
    CLI["CLI 选模型和工作目录"] --> Entry["内核开始一轮"]
    Entry --> Prepare["适配层组装请求"]
    Prepare --> Count["计数并检查上下文"]
    Count -->|放得下或提供方负责窗口| Send["流式调用模型"]
    Count -->|超限或计数失败| Stop["记日志并结束"]
    Send -->|完整工具调用且可继续| Tool["校验并执行工具"]
    Tool -->|结果匹配调用 ID| Entry
    Send -->|答案或停止条件| Stop
```

### 谁持有状态

| 位置 | 持有的东西 | 谁使用 |
|---|---|---|
| CLI | 用户任务、工作目录、选择的模型、预算和日志目录 | CLI 在开始时把配置交给内核与适配层 |
| `loop.run` | 轮次、累计用量、最近的可用回答和统一的当前会话 | 内核按这些信息决定叫模型、派工具还是结束 |
| 适配层 | 稳定的系统指令、模型配置和协议编码规则 | 用来构建下一次可续接的请求 |
| `EventLog` | 会话 ID、递增序号和本次运行的记录 | 事后查看工具结果、用量、停止原因和耗时 |

`ToolCall` 带调用 ID、工具名和原请求参数。`ToolResult` 带同一个 ID、结果文本和错误标记。`ModelReply` 带用户可见内容、循环可判读的停止原因、提供方原始状态及完整用量，还带原协议的续接内容供日志记录。`RunResult` 是 CLI 最后输出的答案、停止原因和累计 token。比如最后一轮提供方可以返回 `end_turn`，但 Wippen 把自己的收尾原因记成 `max_turns`，日志保留两者。[循环实现](../wippen/loop.py)

### 从命令行读到循环

| 函数 | 输入、输出与关键判断 |
|---|---|
| `cli.main` | 接收命令行参数。先检查模式和参数范围，再加载开发仓库的 `.env`，已有环境变量优先。假模式直接输出固定答复，真实模式交给 `_run_provider`。 |
| `cli._run_provider` | 根据参数选择 SDK、模型和工作目录，读取根目录的 `AGENTS.md` 并拼入系统指令。打开本次日志，记下实际使用的工具、窗口和请求选项，再调用循环。运行结果转成 stdout 的一条 JSON。 |
| `cli._run_provider.display` | 接收一段模型文本，直接写 stderr。它同时通知外层本次是否真的显示过文本，以便在结束时换行。 |
| `cli._resolve_limits` | 通过模型 ID 找窗口配置。已知模型的窗口允许调小，并继续使用其输入和输出上限。自定义模型通过参数声明窗口。 |
| `_fake_adapter.complete` | 接收任务参数，返回固定文本。这个入口用来验证包、CLI 和 JSON 输出可以离线运行。 |
| `loop.ModelSession.prepare` | 内核依赖的协议接口。输入只读的会话快照和本轮工具许可，输出绑定了适用操作的 `PreparedTurn`。 |
| `loop.run` | 每轮先检查上下文，再计模型和工具时间。收到完整模型响应后先记 `model.finished`，只有工具可用、累计预算未耗尽且还有下一轮时才执行工具。返回 `RunResult`。 |
| `loop.run.mark_output` | 在第一条可观测输出到达时记一次时间。工具调用或推理输出也可能先于正文。 |
| `loop.run.show` | 处理非空文本片段，记录第一次正文到达，并累计实际写终端的时间。 |
| `loop._prepare_turn` | 先计数，再根据策略判断是否压缩。压缩只在完整工具批次后发生，返回的新窗口会再计一次。记录 `context.checked` 与 `context.compacted`，并把压缩用量交给循环累计。 |
| `loop._checked_count` | 验证提供方返回的输入计数是非负整数，再允许它参与窗口判定。 |
| `loop._record_timing` | 记录整轮时间、模型时间、工具时间和剩余的 harness 时间。把 `count_ns`（含重计数）和 `compact_ns` 加总为 `context_ns`。本地 `harness_ns` 扣除生成、工具与上下文 API，终端写入仍计在本地。 |
| `tools.ToolRegistry.execute` | 查找工具、校验参数、记录副作用审批，执行后返回带调用 ID 的 `ToolResult`。 |
| `tools.read_file_tool` | 把读取处理函数绑定到工作目录。省略或传 `null` 的 `offset` 从文件开头读。 |
| `tool_batches.record_skipped` | 给已经收到但未执行的工具请求逐个写结果，保留调用 ID 和原因。 |
| `tool_batches.execute_tool_batch` | 验证调度分组并按序执行，工具耗时取执行区间的并集。会话线程负责写日志和收集取消时的结果。 |

[CLI 实现](../wippen/cli.py) · [循环实现](../wippen/loop.py) · [假适配层](../wippen/_fake_adapter.py)

### 三种协议各自怎么接

在 Anthropic Messages 中，调用对应 `tool_use`，结果放进紧跟其后的用户消息，匹配字段是 `tool_use_id`。在 OpenAI Responses 中，调用和结果在输入数组里各占一个项，匹配字段是 `call_id`。Chat Completions 的结果是带 `tool_call_id` 的 tool 消息。内核读取通用调用及结果，适配层按协议回传保存在消息上的 thinking 或 reasoning 项。

| 函数 | 输入、输出与关键判断 |
|---|---|
| `anthropic_messages.AnthropicSession.__init__` | 保存客户端、模型、固定系统指令和输出上限。 |
| `anthropic_messages.AnthropicSession.prepare` | 从内核快照编码用户消息、原生助手块和整批 `tool_result`。最后一轮还追加一条 system 收尾提示，并用 `tool_choice` 禁用工具。计数与发送都绑定这些字段。 |
| `anthropic_messages.AnthropicSession._prepared` | 将计数、发送和压缩绑定到同一份有序 Messages 请求。 |
| `anthropic_messages.AnthropicSession._messages_api` | 按本轮是否携带 beta header，选择标准或 beta Messages 资源。 |
| `anthropic_messages.AnthropicSession._count_input` | 向 API 请求输入计数。启用旧结果清理时，也保留服务返回的原始计数，用有效计数做准入。 |
| `anthropic_messages.AnthropicSession._compact` | 在完成批次后只摘要较早的前缀，将签名摘要和未经修改的最后一对调用及结果依次放回。续接后仍能开启服务端清理。摘要使用本轮的输出上限，用量按 `usage.iterations` 累计，失败也保留已报告的用量。 |
| `anthropic_messages.AnthropicSession._send` | 读取事件直至 `message_stop`，按内容块索引收集参数片段。工具轮只接受完整且可解析的参数，校验调用 ID。保留原始 assistant 块，包括签过名的 thinking，累计输入、输出和缓存读写 token。 |
| `anthropic_messages._encode_messages` | 编码签名摘要、原生助手块和普通输入，保留原生项的顺序与内容。 |
| `anthropic_messages._usage_tokens` | 对一次 Anthropic 用量记录加总普通输入、缓存读写和输出。 |
| `openai_responses.ResponsesSession.__init__` | 保存客户端、模型与稳定配置。 |
| `openai_responses.ResponsesSession.prepare` | 由内核快照生成原生输入数组。工具失败时输出带错误标记的 JSON 文本。最后一轮追加 developer 收尾提示。 |
| `openai_responses.ResponsesSession._prepared` | 将计数、发送和压缩绑定到同一个 Responses 输入数组。 |
| `openai_responses.ResponsesSession._count_input` | 把同一份输入、instructions、工具、推理设置和工具选择送到 Responses 计数接口。请求显式使用 `truncation="disabled"`。 |
| `openai_responses.ResponsesSession._compact` | 调用独立压缩接口，从原生 JSON 完整采用返回的窗口。这样保留的用户输入项不会被 SDK 的输出类型转换。核对窗口含加密压缩项，再追加本轮控制消息。 |
| `openai_responses.ResponsesSession._send` | 通过 `store: false` 流式调用，等待终止事件。把协议状态规范化为循环能用的结果。`response.completed` 内还会检查函数项状态与 ID，完整有效的返回项才进入续接历史。累计量取 API 的 `total_tokens`。 |
| `openai_responses._encode_input` | 将 checkpoint、原生助手项和由内核提供的新输入依序写入无状态请求。 |
| `chat_completions.ChatCompletionsSession.prepare` | 从内核快照构造 system、user、assistant 和 tool 消息，使用流式请求和独立的用量记录。 |
| `chat_completions.ChatCompletionsSession._send` | 按调用索引拼接并验证参数片段，收到结束原因后继续读取用量。内核用已知总用量判定工具轮是否有预算。 |
| `chat_completions._CallFragments.add` / `.finish` | 验证 ID 稳定并收集片段。完成时生成通用调用，同时保留原始参数字符串供后续请求发送。 |
| `chat_completions._encode_messages` | 保留 assistant 的原始消息及 reasoning 字段，用 `tool_call_id` 配对结果。 |
| `messages.validate_tool_arguments` | 三个适配层先解码，再检查值是可序列化的 JSON 对象。非法参数会被拒绝。 |

最后一轮关闭工具时，各协议仍发送原工具定义。区分模型流和工具派发也很重要。比如已显示了「我先读文件」，且已经收到了部分调用参数，此时断流，适配层会报模型调用失败，执行层收不到可运行的调用。完整的 OpenAI 回复里如果某个工具项仍被标为未完成，内核也会收到错误结果及原生诊断数据。[Anthropic 适配层](../wippen/anthropic_messages.py) · [OpenAI 适配层](../wippen/openai_responses.py)

### 日志怎样解释这次运行

正常工具轮的顺序是 `turn.started` → `context.checked` → `model.started` → `model.finished` → `tool.started` → `tool.finished` → `turn.finished`。上下文超限时仍能看到 `context.checked` 和这一轮的时间，生成时间是 0。这让单次请求没能发出、请求已发但断流、工具运行出错三种情况在日志中各有对应的证据。

| 函数 | 输入、输出与关键判断 |
|---|---|
| `events.EventLog.__init__` | 接收日志目录，给本次运行创建随机会话 ID 和独立的文件路径。 |
| `events.EventLog.__enter__` | 创建目录并独占创建日志文件，设置新文件只允许当前用户读写，返回日志对象。 |
| `events.EventLog.__exit__` | 关闭文件并释放句柄，异常照常向调用方传播。 |
| `events.EventLog.append` | 接收事件名和数据，补上格式版本、会话 ID、序号和 UTC 时间。每条记录写一行，flush 后再递增序号。 |

[事件日志实现](../wippen/events.py) · [v1 字段与样例](session-format.md)

## 上下文管理

### 同一个任务里有几种预算

1. **窗口预算**限制一轮。先为模型输出预留空间，输入的上限取 `min(窗口大小 - 输出预留, 模型独立的输入上限)`。没有独立输入上限的模型只取前一项。比如实验里把窗口设为 512、输出预留设为 500，输入最多能用 12 个 token。两家计数接口都判定样例超过这个输入上限，生成请求数为 0。
2. **累计 token 预算**限制一个任务的多轮消耗。当前以模型响应返回的用量累计。超过预算时就不再为下一轮派工具。一次已发出去的生成仍可能把累计量推过阈值。
3. **单次文件结果的字符上限**限制工具塞进上下文的文本。现在一页最多 10,000 个解码后的字符，页尾提示另外追加。字符数和两套协议的 token 数有自己的计量单位。

窗口里实际计数的是本轮准备好的协议请求。它包括系统指令、任务、之前的对话、工具定义、刚拿到的工具结果，以及最后一轮可能追加的提示。绑定这份已准备请求的 `PreparedTurn` 同时提供 `count_input` 和 `send`，所以计数结束后没有第二套代码重新组装历史。

| 函数或对象 | 在上下文路径里的责任 |
|---|---|
| `context.ContextLimits.allowed_input` | 只做预算算术。给它输出预留量，就能计算本轮允许的输入 token 数。它无需知道工具、历史、命令行或 SDK。 |
| `context.ContextPolicy.reason` | 先判断手动触发。末轮放得下时，无需自动压缩就能收尾。其他轮按有效输入和阈值决定。每个已完成工具批次至多发一次压缩请求。 |
| `context.PreparedTurn` | 保存输出预留量，并绑定当前请求的操作。调用 `count_input()` 得到提供方的输入计数，`send(on_output, on_text)` 发起生成，`compact()` 返回新的待发请求。 |
| `context.InputCount`、`context.CompactedTurn` | 前者区分服务实际计数和可选的清理前计数。后者把新请求、原生续接数据、停止原因与压缩本身的用量一起交回内核。 |
| `workspace._read_page` | 解析工作目录和目标路径，检查范围、环境文件名和文件类型。读取一页并额外读一个字符来识别是否还有内容。 |
| `workspace.read_text` | 用有界读取返回一个页，必要时追加字符偏移供工具回读。 |
| `workspace.read_instructions` | 读取完整的 `AGENTS.md`。超过字符上限时明确报错，避免将截断的规则和工具分页提示写进系统指令。 |

两家 SDK 的计数响应与生成用量分别记录。Anthropic 官方把前置计数描述为估计值，后续还是以生成响应报告的原始 `usage` 为准。计数请求有自己的网络往返，因此 `context_ns` 单列于本地耗时之外，生成计时从真正发起生成时开始。[预算实现](../wippen/context.py) · [文件读取](../wippen/workspace.py) · [Anthropic 计数](https://platform.claude.com/docs/en/build-with-claude/token-counting) · [OpenAI 计数](https://developers.openai.com/api/reference/resources/responses/subresources/input_tokens/methods/count)

### 压缩、清理和缓存实测

2026-11-30 在本机通过非交互 CLI 连接 Haiku 5.5 和 GPT-6.2 Sol。下表来自复查修正前的版本，压缩当时尚未保留 Anthropic 最新工具批次。合成任务先读入口文件，再按文件给出的路径读尾部标记。要求同时保留第一轮给出的输出约束。每组是一次运行，暖缓存组重复了前一组的输入。两边都答出标记 `314159` 并保留 `ORCHID`。耗时为三轮总和，包含计数与可能的压缩。

| 协议和运行方式 | 第三轮输入 token | 第三轮缓存读 / 写 | 任务累计 token | 总耗时 |
|---|---:|---:|---:|---:|
| Anthropic 首次运行 | 13,570 | 11,400 / 2,168 | 34,665 | 4.510 s |
| Anthropic 重复运行 | 13,570 | 13,568 / 0 | 34,559 | 4.153 s |
| Anthropic 清理旧结果 | 11,610 | 9,370 / 2,238 | 32,860 | 5.399 s |
| Anthropic 手动压缩 | 9,694 | 0 / 9,692 | 44,570 | 6.233 s |
| OpenAI 首次运行 | 4,081 | 1,501 / 1,341 | 8,135 | 7.245 s |
| OpenAI 重复运行 | 4,081 | 2,842 / 0 | 8,135 | 4.672 s |
| OpenAI 手动压缩 | 1,419 | 0 / 0 | 9,574 | 9.614 s |

Anthropic 清理组的计数在同轮从 13,570 降至 11,610。生成端也确实报告清理了一项旧工具结果。OpenAI 使用按协议返回的原生窗口清理历史。手动和自动压缩还各在两套协议上用单次文件读取验证过，自动组以 850 个输入 token 为阈值，确认实际出现 `trigger=automatic` 的日志并完成续接。数据反映这些样例中的行为。两家压缩均让下一次输入变小。这次仅剩一轮，压缩结束后的任务累计用量更大。现在末轮输入放得下时会跳过自动压缩。

要复现表中的任务结构，可以让 `first.txt` 指向 `tail.txt`，在尾文件顶部放标记。每个文件附加数千字符的普通文本，工作区的固定 `AGENTS.md` 保持足够长。两组都运行 `--max-turns 3`。Anthropic 添加 `--anthropic-prompt-cache`，清理组再添加 `--clear-old-at 1000`，压缩组添加 `--compact-after-turn 2`。从 `context.checked`、`context.compacted` 和 `model.finished` 读取用量与服务实际应用的编辑。

协议依据查阅于 2026-11-30。[Anthropic 按需压缩](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) · [Anthropic 结果清理](https://platform.claude.com/docs/en/build-with-claude/context-editing) · [Anthropic 缓存](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) · [OpenAI 压缩](https://developers.openai.com/api/docs/guides/compaction) · [OpenAI 缓存](https://developers.openai.com/api/docs/guides/prompt-caching)

同日在修正版本复跑，两家都在官方 API 上完成压缩续接，回报了任务要求的标记，四项耗时也与整轮相加一致。Anthropic 先压缩较早的历史，再读取下一份文件。续接后的生成日志显示清理了一个旧工具结果，确认签名摘要与清理规则可以同轮使用。另一次让模型在末轮复述三个文件的细节，它报告有一项已随更旧的结果被清理。这批结果仍留在 JSONL，模型要取回原文需要在还有工具轮时回读。原生压缩额外保留最新一批的方式见官方文档。[Anthropic 保留近期轮次](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)

### 双协议编程验收

用相同的合成 `scores.py` 与 `contract.txt` 测修复任务。原函数 `fetch_score(name)` 直接调用 `score_source(name)`，用户要求只修改前者并保持签名。约定是连接错误最多重试一次，第二次错误继续抛出，其他异常立即传播，缺失值继续返回 `None`。通过 `--compact-after-turn 1` 在读完文件后压缩，再由模型给出修复。

两家都生成了只修改 `fetch_score` 的同一份代码。将各自的输出放进隔离的临时目录核对，函数签名与五个行为用例均通过。两边的事件日志各 15 条。另使用本地模拟服务，在工具响应只收到一部分时给 CLI 发送真实 SIGINT，得到退出码 130、可解析的 JSON 和 JSONL，以及零次工具派发。

| 协议 | 生成 | 工具 | 旧版 Harness（含上下文） | 旧版上下文准备 |
|---|---:|---:|---:|---:|
| Anthropic Messages | 2,051.445 ms | 0.542 ms | 3,489.937 ms | 3,488.986 ms |
| OpenAI Responses | 3,666.759 ms | 0.688 ms | 4,954.462 ms | 4,953.157 ms |

旧版把上下文准备计入 harness。扣掉表中这项，剩余约 0.951 ms 和 1.305 ms。旧版准备时间也包含少量本地工作，因此这个差值只用于理解旧口径。新日志以 `count_ns + compact_ns` 单列上下文 API 耗时，本地 harness 包括准备、记录和展示。启动另测。2026-11-30 在本机分别启动五个进程取中位数，CLI 帮助 39.3 ms，Anthropic SDK 导入并创建客户端 377.5 ms，OpenAI SDK 导入并创建客户端 217.7 ms。这两次样例的主要耗时来自生成与上下文 API，启动样例也低于路线图的一秒阈值，当前继续用 Python。[语言选择条件](plan.md#决策记录)

### 大文件怎样读到第二页

实测用的合成文件前 10,000 个字符是填充文本，尾部放了 `Marker: 314159`。第一轮模型从偏移 0 开始读，结果附带 `offset=10000`。第二轮模型用这个偏移调用同一个工具，读到标记。第三轮模型回报 **314159**。两种协议都通过了这条路径。

这里选择字符偏移，是为了处理一行特别长或者一行包含中文、emoji 的文件。读取时跳过已经解码的字符，保证接着上一页继续。向前多读一个字符可以区分「正好一页，到此结束」和「正好一页，还有下一页」。现有实现从文件开头分块跳到偏移，内存只和页大小有关。越往后读，遍历前面字符的开销会增长。分页期间文件内容变化也会改变偏移的含义。[分页与预算测试](../tests/test_context.py)

### 设计取舍

上下文检查放在适配层组装请求之后、模型生成之前。这样计数用的是真正会发送的系统指令、历史和工具定义。每轮先留出回答空间，超限直接停止并记出原因。大文件按字符分页，模型可以根据实际需要继续读。协议特有的思考块和加密推理项保留在原协议历史里。这条链路用一个小文件、一个必须读第二页的大文件和一个人为压低的窗口，在两家 API 上验证过。

三个值得追问的地方：

- **为什么多一次 API 往返？** 取舍是前置计数增加延迟，但能用提供方的计数规则检查完整请求。日志把这部分耗时单列出来，后面可以用数据决定是否值得减少计数频率。
- **预算检查过了，为什么累计量仍可能超？** 窗口检查管理一轮能否容纳，累计预算基于实际返回的用量。当前实现把累计阈值执行在调用之间，发送后产生的 token 无法撤回。
- **历史越来越大怎么处理？** 已完成的工具批次才进入压缩。先用支持清理的协议减少旧原文，再按有效输入判断是否压缩。Wippen 保留原日志和原生续接数据。输入缩短之后还要看整次任务的用量，实测中曾出现压缩后单轮更短、整次任务用量更高。[上下文设计](architecture.md#上下文的两条约束)

## 与学习原型的对应

原型的 `main`、`agent_loop`、`execute` 对应现在的 `cli.main`、`loop.run`、`loop._execute`。`require_str` 的参数检查并进执行层，`truncate` 与 `read_file` 的读取职责归入 `workspace.read_text`。原型的 `run_tools` 负责批次调度，正式包当前的只读调用按原顺序逐个执行。`run_python` 属于原型的实验能力，正式包本阶段对模型只开放 `read_file`。学习原型也能用来回看从一次 Anthropic 调用到协议无关内核的变化。[原型源码](../prototype/agent.py)
