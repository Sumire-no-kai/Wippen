# Wippen 的计划

这份文档原来是学习笔记 [Harness 导论](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/Harness/00-what-is-harness/README.md) 里的「项目目标」一节，2026-11-29 Wippen 单独建仓库时搬到这里。学习笔记那边只留简短的目标和这里的链接。

## 目标与范围

> **最终目标：用 Python 做一个自己的 coding agent harness，名字叫 Wippen，终端命令也是 `wippen`。** 每学完路线图里的一个组件，就把它加进这个 harness；设计上参考 Codex、Claude Code、OpenCode、DeepSeek Harness 等现有产品的长处，并在笔记里写清楚自己的取舍。

> **挑战：在自己的 harness 上挑一个或几个具体问题做优化，用同一组任务、同一个模型对比，尽量追平甚至超过现有的开源 harness。比的不只是正常情况下的表现，还有遇到故障时的稳健性。**

范围：

- **只做 harness，不做模型，但不绑定某一家。** 支持多家模型是这个项目的目标之一，不是以后再加的功能：
  - 按**接口协议**适配，而不是按厂商，一共三个适配层：
    1. **Anthropic Messages**：Anthropic 的模型。
    2. **OpenAI Chat Completions**：DeepSeek、GLM、Kimi 这类提供 OpenAI 兼容接口的平台。目标是在 harness 里选好平台、贴上 API key 就能用。
    3. **OpenAI Responses**：OpenAI 自家的模型。
  - 两套 OpenAI 格式差别很大，必须各做一个适配层：工具定义一个嵌套、一个平铺；工具调用一个是 `tool_calls`，一个是带 `call_id` 的 `function_call` 输出项；工具结果一个是 `role: "tool"`，一个是 `function_call_output`；流式输出一个是 delta 片段，一个是带类型的事件；用量和停止原因的字段名也不同。
  - Gemini 走哪种格式还不确定，也要适配。每个平台的兼容程度，接入时逐个核实。
  - 内核从一开始就不绑定某一家：每种协议一个适配层，把请求和响应转换成内核自己的格式。
  - 学习阶段用的模型：Anthropic 用 `claude-haiku-5-5`，OpenAI 用 `gpt-6.2-sol`。已在 2026-11-30 通过 OpenAI 模型接口核实本项目账号可访问 `gpt-6.2-sol`。
  - OpenAI 自家的模型一律走 Responses。阶段 1 做 Anthropic Messages 和 OpenAI Responses 两个适配层；Chat Completions 适配层在阶段 2 和平台预设一起做。
- 命令行界面，单用户，本地运行。这是学习项目，不追求做成产品。
- 代码在这个仓库里，学习笔记在 [LLM-Applications-and-Agents](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents)。笔记里的实验专门观察某一个现象，Wippen 是一份持续生长的完整项目。每完成一篇笔记，这里打一个 git 标签（例如 `harness-note-02`），笔记引用那个版本。[`prototype/`](../prototype/) 保留了第 1 篇手写的 agent loop。正式包的只读任务可从 CLI 通过 Anthropic Messages 或 OpenAI Responses 运行。
- **名字的来历**：wippen 是钢琴击弦机里的联动杠杆，把琴键的动作传给弦槌。harness 也是这样一个中间环节：模型提出想调用什么工具，harness 把它变成受控的执行。读作 WIP-en。

要加进去的能力，以及各自参考的重点：

| 能力 | 路线图 | 对照学习的重点 |
|---|---|---|
| agent loop、停止条件、错误回传 | [M1](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m1harness-本体与-agent-loop)（[第 1 篇](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/Harness/01-agent-loop/README.md)） | 各家的 loop 有什么不同 |
| 上下文管理：token 计数、清理旧工具结果、compaction、prompt cache | [M2](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m2提示词工程上下文工程与-harness) | 各家什么时候压缩、压缩保留什么 |
| 工具设计、MCP 客户端 | [M3](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m3工具与-mcp) | 内置工具怎么选、怎么接 MCP |
| skills 按需加载、subagent | [M4](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m4skillssubagents-与多-agent) | Claude Code 的 skills，DeepSeek Harness 的插件设计 |
| hooks | [M5](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m5hooks-与生命周期) | 生命周期事件怎么设计 |
| 沙箱：macOS 上用 Seatbelt，Linux 上用 bubblewrap | [M6](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m6沙箱与隔离) | Codex 的 `sandboxing` 等 crate |
| 权限：allow / deny / ask 规则与审批 | [M7](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m7安全与访问控制) | Codex 的 `execpolicy`，Claude Code 的权限模式 |
| 记忆、会话保存与恢复 | [M8](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m8记忆)、[M9](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m9规划持久执行人工介入错误恢复) | 会话记录怎么存，怎么从中断处恢复 |
| eval 与 tracing | [M10](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#m10评估与可观测性) | 怎么证明它「做得好」 |

## 功能清单

上面的表是按路线图的模块分的。落到具体功能，计划实现下面这些。「来源」一列里，**路线图**表示路线图里有对应的知识点；**常见**表示主流 coding agent harness 普遍有、但路线图没有单独列出的功能；**自己的需求**表示我自己用的时候想要、现有产品做得不好的功能。这份清单是按我目前的了解列的，各家具体怎么做，写到对应那一篇时再逐项核实。

| 组 | 功能 | 来源 |
|---|---|---|
| 循环与模型 | agent loop：多轮工具调用，按轮数、token 和费用设上限 | 路线图 M1 |
| | 流式输出；按 Ctrl+C 能中断当前这一轮，不丢会话 | 常见 |
| | 模型接口：按协议适配，三个适配层：Anthropic Messages（Anthropic 的模型）、OpenAI Chat Completions（OpenAI 兼容平台）、OpenAI Responses（OpenAI 自家的模型）；内核与提供方无关；base URL 可配置 | 范围 |
| | 平台预设：常见平台（DeepSeek、GLM、Kimi、Gemini 等）的地址和模型名内置成预设，选平台、贴 key 就能用 | 范围 |
| | 错误恢复：API 出错时退避重试，工具出错以 `is_error` 回传，输出被截断时的处理 | 路线图 M9 |
| 上下文 | token 计数，显示用量和费用 | 路线图 M2 |
| | 清理旧的工具结果；自动和手动 compaction | 路线图 M2 |
| | prompt cache：保持前缀稳定 | 路线图 M2 |
| | 自动加载项目指令文件（`AGENTS.md`） | 常见 |
| | 工具结果截断和分页 | 路线图 M2 |
| 工具 | 内置工具：读文件、编辑文件（精确替换）、执行 shell 命令、按文件名和内容搜索 | 常见 |
| | 待办清单工具，让模型自己跟踪多步任务 | 常见 |
| | 只读工具并行执行，有副作用的串行 | 路线图 M1 |
| | 多工作目录：启动时用参数添加，会话中途用斜杠命令添加；读写和搜索工具、沙箱、权限规则都按目录列表生效；附加目录默认只给文件访问，不加载其中的 `AGENTS.md` 和 skills，显式打开才加载；每个附加目录可以单独设成只读；添加目录时触发 hook | 常见 |
| | MCP 客户端：stdio 和 Streamable HTTP | 路线图 M3 |
| | 工具定义延迟加载 | 路线图 M3 |
| 扩展机制 | skills：按需三级加载 | 路线图 M4 |
| | subagent，最后做成完整的：独立上下文；工具集可以配置，包括写文件、跑命令的工具；可以并行派出多个；各自有轮数和预算上限；结果作为 tool_result 交回主 agent；权限规则、沙箱范围和审批方式从主 agent 继承。阶段 2 先做只读版；阶段 3 沙箱和权限做完后补成完整版，但同时只放一个能写的，或者几个各写互不重叠的目录；阶段 4 有了检查点和回滚，再让多个能写的 subagent 完全并行。子 agent 的权限、沙箱范围和审批只能比主 agent 更严；审批统一回到主会话；限制嵌套深度和同时运行的个数 | 路线图 M4 |
| | 多个 agent 组队协作：几个地位平等的 agent 长时间同时工作，互相发消息、共用一份任务清单。放在阶段 4，建在会话恢复、检查点和回滚、错误恢复之上，另外需要：每个 agent 一个信箱，消息持久保存、进程重启后也在；一份共用任务清单，任务可以认领（认领时加锁）、可以互相依赖；一个固定的带头 agent 负责派活和汇总；每个会话的事件日志同一时间只允许一个写入者 | 路线图 M4 |
| | hooks：工具调用前后、会话开始和结束等节点 | 路线图 M5 |
| | 自定义斜杠命令 | 常见 |
| 安全 | 权限规则 allow / deny / ask，人工审批 | 路线图 M7 |
| | 权限模式：默认、自动接受编辑、只读的规划模式 | 路线图 M7 |
| | 沙箱和网络白名单；秘钥不进上下文、不进沙箱 | 路线图 M6、M7 |
| | 最小版污点追踪（见设计原则） | 路线图 M7 |
| | 审计日志 | 路线图 M7 |
| 状态 | 只追加的事件日志（见设计原则） | 设计原则 |
| | 会话保存、恢复；从第 N 步分叉重跑 | 路线图 M9 |
| | 文件改动的检查点和回滚 | 常见 |
| | 跨会话的记忆 | 路线图 M8 |
| 界面与运行 | 交互式命令行 | 常见 |
| | 非交互模式：一条命令跑完一个任务，结果输出为 JSON，评测和 Tapedeck 都靠它 | 常见 |
| | 配置分层：用户级和项目级 | 常见 |
| | 用 `@` 引用文件和目录：模糊搜索选文件，默认跳过 `.gitignore` 里的文件；小的文本文件直接带进对话，大的只带路径，目录只带一层文件列表，可以只引用几行（见下面「附件与文件引用」） | 常见 |
| | 附件：图片和 PDF，可以粘贴、拖入、用 `@` 引用，非交互模式用 `--image` 参数；按当前模型能力检查，超大图片自动缩小 | 常见 |
| | 截图：一条斜杠命令直接调用系统截图（先做 macOS），截完自动附进下一条消息 | 自己的需求 |
| 评估与观测 | tracing：每轮耗时拆成生成、工具、上下文 API 与本地 harness 四项 | 路线图 M10 |
| | eval：20 个任务、每个 5 次，以及配合 Tapedeck 的稳健性测试 | 路线图 M10 |
| 扩展目标 | 浏览器操作：优先读页面的结构化文本，读不出来才截图 | 核心完成后 |
| | 桌面操作（computer use） | 浏览器之后 |

**扩展目标是计划要做的，只是排在核心之后。** 加上 computer use 不会改变项目的性质：它只是多一项工具能力，harness 仍然是 coding agent，循环还是同一个循环。先做浏览器，是因为本地搭几个测试网页就能用脚本判分；它也顺便检验架构，如果加这项能力需要改内核，说明扩展机制没设计对。

多个 agent 组队协作和 subagent 不是一回事：subagent 是主 agent 临时派出一个助手，助手做完把结果交回来就结束；组队协作是几个地位平等的 agent 长时间同时工作、互相发消息。两者能写文件、跑命令以后，都必须受同样的权限和沙箱约束，所以完整的 subagent 等阶段 3 的沙箱和权限做完再补全。组队协作还要几个 agent 长时间同时工作，中途难免有成员崩溃、API 超时或者改坏文件，所以再往后放到阶段 4，用上那里的会话恢复、检查点和回滚。

**明确不做**：

- 图形界面、云端运行。
- 多用户：很多人共用一套部署好的 harness，要有账号、角色和彼此隔离的数据。这个项目只给我自己在本机用。路线图 [7.4](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#74-多用户多角色限制-tools-和-skills) 讲的按角色限制工具，会在笔记里做成小实验，不做进项目。
- 常驻后台的服务进程：harness 作为一个一直在后台运行的程序，命令行、网页等各种界面再去连接它。这个项目是运行命令时启动，任务结束就退出。

**以后再定**：IDE 插件。

## 附件与文件引用

**原则：别反人类。** 交互方式沿用大家在 Claude Code、Codex 里已经用惯的；默认就能用，不用先配置；能自动处理的自动处理；出问题时用人话说清楚该怎么办，而不是丢出一个 API 报错。

下面每一条都注明参考了谁。各家的做法是 2026-11-29 读源码和官方文档查的，数字照原文抄录，不是我测的。

**1. `@` 引用文件**

- 输入 `@` 后模糊搜索文件，选中后插入。Claude Code、Codex、OpenCode 都是这样。
- 默认跳过 `.gitignore` 里的文件：Claude Code 的 `respectGitignore` 默认打开，Codex 的文件搜索、Gemini CLI 的 `@`、Aider 的 `/add` 都遵守 `.gitignore`。
- 引用的是文本文件：内容直接带进对话，前面标上文件路径，Gemini CLI、OpenCode、Aider 都这样做。文件太大时只带路径，让模型自己用读文件工具去读：Claude Code 对超过 256KB 的文本文件就是这样处理的，Codex 一律只带路径。
- 引用的是目录：只带一层文件列表，不带内容，和 Claude Code、OpenCode 一样。
- 可以只引用几行，例如 `@src/auth.py#20-45`，来自 OpenCode。
- 引用的是图片或 PDF：当作附件处理，和 Codex 一样，见第 2 条。

**2. 附件**

- 支持的类型：图片（PNG、JPEG、GIF、WebP）和 PDF。这几种是 Claude Code、Codex、OpenCode 共同支持的范围。音频、视频、Office 文档先不做。
- 添加的方式，越多越好、都不用学：
  - 粘贴剪贴板里的图片（`Ctrl+V`），输入框里显示一个 `[图片 1]` 这样的标记，和 Claude Code 一样；
  - 拖入文件，或者粘贴一个图片路径，自动识别成附件，Codex 就是这样；
  - 用 `@` 引用图片或 PDF；
  - 非交互模式用 `--image 文件`，可以写多个，来自 Codex。评测和 Tapedeck 都要靠它。
- 图片太大就自动缩小、重新压缩，不让用户自己处理。Codex 把长边超过 2048 像素的图片缩小，OpenCode 的默认上限是 2000×2000、base64 后不超过 5MB。Wippen 的上限按各家模型的官方文档设在适配层里，不在内核里写死。
- 单个附件设一个大小上限：Gemini CLI 是 20MB，OpenCode 是 20MiB，Wippen 也先定 20MB。
- 页数多的 PDF 不整份塞进去，而是交给读文件工具按页读取。Claude Code 对超过 10 页的 PDF 每次最多读 20 页。

**3. 按模型能力检查**

Wippen 要接很多家模型，有的不支持图片或 PDF，所以这一条最重要。

- 每个适配层和平台预设都声明模型能接收哪些输入。Codex 用 `input_modalities`，OpenCode 用 `capabilities.input`，Aider 用 `supports_vision` 和 `supports_pdf_input`。
- **添加附件的那一刻就提示**，不等发出去再报错。例如：「当前模型不支持图片，可以换用某某模型，或者去掉这张图」。Aider 在 `/add` 时就拒绝，Codex 会在界面里关掉图片粘贴。
- 能转成文字的就转。PDF 发给不支持 PDF 的模型时，先问一句要不要提取其中的文字再发送。这一条是我自己加的，几家都没有。
- 会话中途换成了不支持图片的模型，历史里的旧图片换成一句占位说明，比如「这里原来有一张图片，当前模型看不到」，并且告诉模型提醒用户。Codex 和 OpenCode 都这样做。
- 不知道一个模型支持什么时，例如用户自己填的平台，先照常发送；如果被拒绝，就把错误翻译成人话，并提供「去掉附件重试」。Codex 在读不到模型信息时，默认当作支持图片。

**4. 和上下文管理配合**

图片占上下文。请求太大时，先把旧图片换成占位说明，再考虑压缩文字。OpenCode 在请求超过 25MiB 时清理旧图片，直到降到 15MiB。具体的阈值放到阶段 1 做上下文管理时再定。

## 设计原则

- **只追加的事件日志是核心数据结构。** 每一次模型调用、工具调用和文件改动，都作为一条事件追加到 JSONL 文件里。transcript、会话恢复、分叉重跑、eval 和耗时拆解都建在它上面。
- **发给模型的内容只追加、不修改。** 顶层 system、工具列表和之前的消息在整个对话里保持不变；新的提醒、权限变化作为新消息追加；中途增减工具和压缩历史，用提供方文档里不改前缀的做法。这样既不会让保留的 thinking 失效，也能让 prompt cache 持续命中。
- **内核是一个库，命令行是薄薄的一层。** 交互式和非交互式两种运行方式共用同一个内核。
- **工具、MCP、skills 走同一个能力注册表，按需加载。** 启动时只放名字和简短说明，用到时再载入完整定义。
- **安全靠确定性的代码，不靠 prompt。** 权限、hooks、沙箱都在执行层生效。agent 之间发的消息和工具结果一样只是数据，不能代替用户批准任何操作。污点追踪先做最小版：来自网页、邮件这类不可信来源的工具结果打上标记，上下文一旦带了标记，就在代码层禁止外发类工具，除非人工放行。
- **数字都要量出来。** 没有测过的效果不写进笔记。

## 路线与里程碑

按阶段推进，每个阶段结束时写成笔记、在这个仓库打一个标签，再同步到 GitHub 和网站。这是计划，不写日期。

| 阶段 | 做什么 | 里程碑 |
|---|---|---|
| 0 打基础（2026-11-30 完成） | 写完笔记第 0 篇；回到第 1 篇，自己修两个遗留问题（到 `max_turns` 时最后一轮的工具白跑；transcript 不记录每轮的 token 用量和停止原因），用自己的话回答路线图 1.2 的三个问题 | **M0（已达成）**：第 0 篇写完；第 1 篇的修复是我亲手写的 |
| 1 建项目、上下文工程（2026-12-01 完成） | 把 `prototype/` 里的 loop 整理成 `wippen` 包；事件日志；非交互模式；Anthropic Messages 和 OpenAI Responses 两个适配层；流式输出，按 Ctrl+C 中断当前这一轮；token 计数、清理旧工具结果、工具结果截断、compaction、prompt cache；自动加载 `AGENTS.md`；每轮耗时拆成四项的实验 | **M1（已达成）**：同一个编程任务，用一条命令分别在 `claude-haiku-5-5`（Anthropic Messages）和 `gpt-6.2-sol`（OpenAI Responses）上跑通，都留下完整的事件日志和耗时数据；用这些数据检查要不要重新考虑语言 |
| 2 工具与扩展机制（交互界面之外的开发任务见[阶段 2 的开发清单](stage-2-tasks.md)） | 统一的内核消息格式和事件日志字段（阶段开头一起设计，在 Chat Completions 适配层之前）；交互式命令行；会话恢复（`--continue`、`--resume`、`/resume`）；配置分层；平台预设和 OpenAI Chat Completions 适配层（给兼容平台用）；内置工具、待办清单；多工作目录（工具层按目录列表工作）；MCP 客户端、工具延迟加载；skills、只读的 subagent（独立上下文、只读工具集）、斜杠命令；附件与文件引用、截图 | **M2**：能在我自己的仓库里真的改代码，开始日常试用。**第一次差距盘点** |
| 3 安全 | hooks；权限规则和模式；多工作目录的沙箱范围和只读设置；沙箱、网络白名单、秘钥隔离；最小版污点追踪；审计日志。沙箱和权限做完后：把 subagent 补成完整版（同时只放一个能写的，或者各写各的目录） | **M3**：安全底线全部通过；完整的 subagent 受同样的权限和沙箱约束 |
| 4 状态与可靠性 | 分叉重跑（会话恢复已提前到阶段 2）；检查点和回滚；跨会话记忆；错误恢复，配合 Tapedeck 注入故障来测；在这些之上，放开多个能写的 subagent 并行，并做多个 agent 组队协作 | **M4**：中断后能恢复；被注入故障时不崩溃、不无限重试；组队协作中有成员失败时，其余成员和整体任务不受影响 |
| 5 评估与对比 | 20 个任务 × 5 次；tracing；和开源 harness 在同一个模型上对比正常表现和稳健性，留出的故障配置最后才跑 | **M5**：第一份对比报告，核心完成。**第二次差距盘点** |
| 6 扩展与挑战 | 浏览器操作，然后桌面 computer use；挑一两个问题做优化 | **M6**：computer use 的测试通过；优化前后有对比数据 |

**各阶段的决策**：哪些已经定了，哪些做到这一阶段时要定。定下来以后写进下面的决策记录，再从「要定」挪到「已定」。

| 阶段 | 已定 | 到这一阶段要定 |
|---|---|---|
| 0 | 用 Python 写；先学 Harness，RAG 暂缓 | 无 |
| 1 | 包名和命令都叫 `wippen`；事件日志用只追加的 JSONL；按协议分三个适配层：Anthropic Messages、OpenAI Chat Completions（兼容平台）、OpenAI Responses（OpenAI 自家模型）；阶段 1 做 Anthropic Messages 和 OpenAI Responses 两个；Anthropic 学习用 `claude-haiku-5-5`，OpenAI 学习用 `gpt-6.2-sol`；base URL 可配置；评测通过命令行运行 harness。阶段 1 使用官方 Python SDK，关闭 SDK 的自动重试；两个适配层各自持有原生历史；事件日志先用临时格式，每条记录带 `version: 0` | 按耗时实验的数据，检查要不要重新考虑语言（条件见决策记录） |
| 2 | 交互界面先做逐行 REPL，不做全屏界面，上下文用量、四项耗时和待办放在底部一行状态里；会话恢复提前到本阶段：`wippen --continue` 接着这个工作目录里最近的一个会话，`wippen --resume` 列出历史会话选一个继续，交互界面里用 `/resume` 在会话之间切换；恢复时按 v1 事件日志原样重建对话，下一次请求的开头不变；只能用原来的协议和模型继续；阶段开头先设计统一的内核消息格式和事件日志字段，两样一起由我亲手设计，再写 Chat Completions 适配层，并把 Anthropic Messages 和 OpenAI Responses 两个适配层改成用它；统一的内核消息格式和 v1 事件日志已采用，字段和样例见 [session-format.md](session-format.md)；subagent 先做只读版；Chat Completions 适配层和平台预设一起做，首批预设是 DeepSeek 和 Kimi，GLM 等它的文档写明支持 `tool_choice: "none"` 再加；MCP 客户端支持 stdio 和 Streamable HTTP；截图先做 macOS；附件先支持图片和 PDF，单个上限 20MB，按模型能力在添加时就检查；多工作目录启动时和会话中途都能添加，附加目录默认只给文件访问、不加载其中的配置 | 第一次差距盘点后补哪些功能；Gemini 走哪种格式 |
| 3 | 沙箱和权限做完后补完整的 subagent，同时只放一个能写的或各写互不重叠的目录；沙箱在 macOS 上用 Seatbelt，在 Linux 上用 bubblewrap；安全靠代码，不靠 prompt；污点追踪先做最小版；每个附加目录可以单独设成只读；子 agent 的权限、沙箱范围和审批只能比主 agent 更严，不能更宽；审批统一回到主会话，没人盯着时审批直接失败，结果交回父 agent；agent 之间的消息不能代替用户批准；限制 subagent 的嵌套深度和同时运行的个数 | 权限规则怎么写（格式和匹配方式）；网络白名单在哪一层实现；嵌套深度和并发数的默认值 |
| 4 | 分叉重跑建在事件日志和阶段 2 的统一内核消息格式上；多个能写的 subagent 并行和组队协作放在本阶段；组队协作用信箱通信，消息持久保存；共用任务清单可以认领（认领时加锁）、任务可以互相依赖；有一个固定的带头 agent，成员失败时通知它；每个会话的事件日志同一时间只允许一个写入者 | 跨会话的记忆存什么、怎么存；信箱和任务清单用什么存（文件还是 SQLite）；成员失败后带头 agent 怎么处理（重试、换人还是停下来问）；几个 subagent 同时写文件时怎么隔离（例如每个用一个 git worktree） |
| 5 | 20 个任务 × 5 次，报告 pass@1、pass^5、token 和花费；任务集和判分脚本与 Tapedeck 共用；故障配置和随机种子留出一份，最后才跑；报告写明我自己的 harness 也参与对比；对比用的模型是 `claude-haiku-5-5` 或 `claude-sonnet-5-5`，二选一，一份报告里所有 harness 都用同一个 | 20 个任务具体是哪些（Tapedeck 如果更早需要，就提前定）；和哪几个开源 harness 比，要逐个核实能不能接入同一个模型 |
| 6 | 先做浏览器操作，再做桌面 computer use | 挑哪一两个问题做优化 |

**差距盘点**：每篇笔记里的「对照真实的 harness」只看那一篇的主题。到 M2 和 M5，还要整体盘点一次：拿 Codex、OpenCode、Gemini CLI、Qwen Code、DeepSeek Harness、Aider 的源码和 Claude Code 的文档，列一张「功能 × 各家」的大表，逐项标出我的 harness 有没有。缺的功能逐个决定补还是不补，并写下原因；要补的加进功能清单。盘点时再核实各家的功能，不凭印象。

以后再说：RAG 主题、IDE 插件。

**完成标准**（要能量出来，不靠感觉）：

- 自己准备 20 个编程任务，每个跑 5 次，报告 pass@1、pass^5、每个任务平均的 token 和花费。这组任务和判分脚本，计划中的 Tapedeck 项目也会共用（见下面的稳健性维度）。
- 安全底线：危险命令会被拦下；沙箱里读不到 `~/.ssh`；网络只能访问白名单里的域名。
- 会话中断后能接着恢复。
- 每个组件都有一张和现有 harness 的对照表。

**挑战怎么比才公平**：同一组任务、同一个模型，只换 harness。哪些开源 harness 能接入同一个模型，要到时候逐个核实；能优化的方向比如每个任务的 token 成本、pass^k 的稳定性、长任务压缩上下文之后的成功率、危险操作的拦截率和误拦率。

**稳健性维度（计划中）**：另一个项目 [Tapedeck](https://github.com/Sumire-no-kai/Tapedeck)，独立仓库，用 TypeScript 写，目前还没有代码。它是一个夹在 agent 和模型 API 之间的本地代理，只改 base URL 就能接入，能注入故障、录制和回放请求、拆解 token 和耗时。两个项目分开写，不合并代码：Wippen 是 Tapedeck 的被测对象，也是参赛者之一；Tapedeck 第 1 周直接拿[第 1 篇的 loop](../prototype/agent.py) 当测试对象。挑战因此多一个维度：在同一组任务、同一个模型（`claude-haiku-5-5` 或 `claude-sonnet-5-5`，二选一）下，比较各家 harness 遇到注入的故障时怎么表现，例如：

- 会不会无限重试；
- 会不会把被截断的输出写进文件；
- tool call 的 JSON 坏了会不会崩溃；
- 故障带来了多少额外的 token 和花费。

Tapedeck 除了 Anthropic Messages 和 OpenAI Chat Completions，还要能代理 OpenAI Responses，因为 Wippen 接 OpenAI 自家模型时用的是它。Tapedeck 仓库的 README 和 AGENTS.md 目前只写了前两种，暂时不改，等 Tapedeck 开始开发时再补。

为了能被这样测，Wippen 要保证三件事：模型的 base URL 可以通过环境变量或参数配置，让请求能经过代理；评测通过命令行运行 harness 本身，不 import 它的 Python 函数；transcript 是纯 JSON。transcript 是 harness 自己的会话记录，用来恢复会话；Tapedeck 录下的是网络层面的请求和响应，两者用途不同，格式分开。

**公平性规则**：

- 自己写的 harness 也参与对比，报告里要写明这一点。
- 故障配置和随机种子留出一份，调试期间不用，最后才跑，防止针对已知的配置调优。

以后路线图的 [9.3 错误恢复](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#93-错误恢复)（「工具连续超时，agent 应该怎么办？」）和 [10.3 成本与延迟](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents/blob/master/ROADMAP.md#103-tracing成本与延迟)，都可以用 Tapedeck 做实验；下一篇「每轮耗时拆成四项」的实验，也可以和 Tapedeck 从代理外部看到的耗时互相印证。

## 决策记录

| 日期 | 决定 | 原因 |
|---|---|---|
| 2026-10-16 | 最终做一个 coding agent harness | 主要参照对象都是 coding agent，对比最直接；能读写文件、执行代码，权限和沙箱的问题是真实的 |
| 2026-10-16 | 模型最多支持 Anthropic、OpenAI 两家，先只做 Anthropic，学习用 Haiku 5.5 | 控制范围；Haiku 5.5 便宜，学习够用 |
| 2026-10-16 | 项目代码暂放本仓库 `coding-agent/`，名字以后再起 | 先开始做，有名字后再决定是否拆成独立仓库 |
| 2026-11-29 | coding agent 和计划中的 Tapedeck 联动：两个仓库、一条主线、不合并代码。coding agent 是 Tapedeck 的被测对象和参赛者之一，共用任务集和判分脚本；挑战加上稳健性维度和公平性规则 | 两个项目互相提供被测对象和测量工具：harness 有了真实的故障测试，测试工具有了真实的被测对象 |
| 2026-11-29 | 事件日志、分叉重跑、最小版污点追踪记为设计原则；内核不做成常驻后台的服务进程 | 这三样让恢复、回放、评测和防注入有共同的基础；后台服务现在是过度设计 |
| 2026-11-29 | computer use 列为扩展目标，核心完成后做，先浏览器、后桌面 | 好的 computer use 是加分项；先把核心做扎实，浏览器版最容易判分 |
| 2026-11-29 | 差异化只选一条：可回放、面向评测，也就是 Tapedeck 加稳健性对比 | 一个卖点做深，比几个都做浅好 |
| 2026-11-29 | 改为同时支持 Anthropic 和 OpenAI，从项目一开始就按两家设计，不再「先只做 Anthropic」 | 不止适配一家是这个 harness 的目标之一；内核一开始就不绑定某一家，比以后再拆容易得多；接入 OpenAI 后，也能和 Codex 在同一个模型上对比 |
| 2026-11-29 | 按接口协议适配模型：Anthropic Messages 加 OpenAI 兼容；DeepSeek、GLM、Kimi、Gemini 等平台选好、贴 key 就能用。OpenAI 侧学习用便宜档的 terra 系列，具体型号接入时核实；OpenAI 自家模型接哪套 API 还在商量 | 很多平台提供的都是 OpenAI 兼容的接口，按协议适配一次能覆盖很多家 |
| 2026-11-29 | 加入「截图与图片输入」：斜杠命令直接调用系统截图，先做 macOS | 在现有的命令行 coding agent 里给截图很不方便，这是我自己用时最想解决的问题 |
| 2026-11-29 | 在 M2 和 M5 各做一次整体的差距盘点，对照成熟的开源 harness 找缺的功能 | 每篇只对照一个主题，容易漏掉整体上缺的东西 |
| 2026-11-29 | 项目命名为 Wippen，品牌和终端命令用同一个词；代码目录从 `coding-agent/` 改为 `wippen/` | 学 Pi、Goose、Amp 的做法：名字短、好记、有自己的来历，回放和评测放在一句介绍里讲。wippen 是钢琴击弦机的联动杠杆，把琴键的动作变成受控的击弦，和 harness 的角色一致；和 Tapedeck 放在一起，一个弹奏、一个录音。最后是在 Wippen 和 Fadec 之间二选一：Fadec 取自航空的 FADEC（全权限数字发动机控制），也就是飞机上全权控制发动机的那台计算机，寓意同样贴切，最终选了 Wippen。2026-11-29 查过 PyPI（含 -agent、-cli、-ai、-code 后缀）、npm、Homebrew 和 GitHub，都没有同名的开发者工具；商标没有查 |
| 2026-11-29 | Wippen 单独开一个仓库，笔记仓库只放笔记；第 1 篇的 loop 复制一份到 `prototype/`，作为 Wippen 的起点 | 名字定下来，项目就该有自己的仓库，方便单独介绍、单独使用；第 1 篇自己那份留在笔记里，笔记的代码片段、实验和链接才不会失效 |
| 2026-11-29 | 加入「多工作目录」：启动时和会话中途都能添加；附加目录默认只给文件访问、不加载其中的配置；每个附加目录可以单独设成只读 | 原型只支持一个 `--workdir`，越早按目录列表设计越省事。2026-11-29 查过：Codex 有 `--add-dir`，把目录加进沙箱的可写范围（源码 `codex-rs/utils/cli/src/shared_options.rs`）；Claude Code 有 `--add-dir`、`/add-dir` 和配置项 `permissions.additionalDirectories`，附加目录默认不加载 CLAUDE.md，官方说法是只给文件访问、不给配置（code.claude.com 的 permissions 和 memory 文档）。两家都没有只读的附加目录，这是可以做得更好的地方 |
| 2026-11-29 | 继续用 Python 写，不仿照 Codex 改用 Rust，也不仿照 OpenCode、Gemini CLI 等改用 TypeScript。出现下面任一情况再重新考虑：阶段 1 的耗时实验显示，harness 自身的耗时超过每轮总耗时的 10%，优化后仍降不下来；延迟导入 SDK 之后，冷启动仍超过 1 秒；要分发给别人用，需要单文件安装。两个阈值是初定的 | 挑战比的 pass@1、pass^5、token、花费和稳健性取决于设计，和实现语言无关。别家选 TypeScript 或 Rust，主要是为了分发和启动速度，对只在本机自己用的学习项目影响小；Aider、SWE-agent 都是用 Python 写的 coding agent（2026-11-29 查 GitHub）。2026-11-29 在本机（Apple M5，Python 3.13.5）量得：解释器启动约 10 ms，导入 `anthropic` 1.15.0 并创建 client 约 390 ms，主要花在 SDK 的类型模块上，可以延迟导入。评测通过命令行运行 harness，以后真要换语言，评测集可以直接当验收测试 |
| 2026-11-29 | 「截图与图片输入」扩展成「附件与文件引用」：`@` 引用文件和目录、图片和 PDF 附件、按模型能力检查、超大图片自动缩小 | Wippen 要接很多家模型，各家能接收的输入不一样，不检查就会直接报错。设计参考了 Claude Code、Codex、Gemini CLI、Aider、OpenCode，原则是别反人类：沿用大家熟悉的操作，出问题时说人话 |
| 2026-11-29 | 标志定为「琴键 W」：五根琴键排成 W，中间按下的那根是黄铜色；配色乌木、象牙、黄铜，字体 Silkscreen 和 JetBrains Mono。规范和标志文件放在 `docs/brand/`，以后的官网、命令行和文档都照它来 | 比较了六个像素风方向（击弦机、提示符、琴键 W、跷跷板、一根琴键、带支点的 w），琴键 W 辨识度最高，缩到 16 px 也认得出；颜色取自钢琴，和名字一致，并且都能对应到标准 ANSI 色 |
| 2026-11-30 | 多个 agent 组队协作从「明确不做」改为扩展目标，排在核心之后，按时间慢慢实现 | 我的原话：「这个还是别明确不做了吧，根据时间慢慢实现，所以是做的」 |
| 2026-11-30 | subagent 不再只做只读的，要做完整的：工具集可配置（包括写文件、跑命令），可以并行，各自有上限，权限和沙箱从主 agent 继承。放在哪个阶段做还没定 | 我的原话：「也不一定只读，我觉得要做那就做个完整点的」。能写文件和跑命令的 subagent 要依赖阶段 3 的权限和沙箱，所以排法要和阶段 3 一起考虑 |
| 2026-11-30 | 定下 subagent 和组队协作的排期：阶段 2 先做只读的 subagent；阶段 3 沙箱和权限做完后，把 subagent 补成完整版，并做多个 agent 组队协作（从扩展目标提前） | 我的原话：「那就阶段 2 先做一个只读，在阶段3 沙箱设计完全后，在吧所有的 subagent 的功能补全，包括多协作」 |
| 2026-11-30 | 调整排期：完整的 subagent 仍在阶段 3 末尾，但同时只放一个能写的，或几个各写互不重叠的目录；多个能写的 subagent 完全并行，以及多个 agent 组队协作，挪到阶段 4 | 完整的 subagent 只依赖阶段 3 的权限和沙箱；组队协作要长时间同时运行，依赖阶段 4 的会话恢复、检查点和回滚、错误恢复，提前做等于先简陋地重写一遍阶段 4 |
| 2026-11-30 | 补齐 subagent 和组队协作的地基：阶段 3 定下子 agent 的权限只能收窄、审批回到主会话、agent 之间的消息不能代替批准、限制嵌套深度和并发数；阶段 4 加上持久的信箱、可认领的共用任务清单、固定的带头 agent、每个会话只允许一个写入者 | 2026-11-30 读了几家的源码和文档：Codex 的子 agent 取主子权限的交集（`codex-rs/core` 的 spawn 和 child_config），信箱在卸载和重启后仍在（`control/mailbox.rs`、`message-board`），会话记录有写锁（`rollout/src/writer_lock.rs`）；Claude Code 的 agent teams 有固定的带头者、每人一个信箱、认领时加文件锁的共用任务清单，审批都回到带头者的会话，其他 agent 的消息不能代替批准（code.claude.com 的 agent-teams 文档，仍是实验功能）；OpenCode 有可恢复的子会话，但没有找到 agent 之间互发消息和共用任务清单 |
| 2026-11-30 | 设计原则加一条：发给模型的内容只追加、不修改 | 修笔记第 1 篇的 `max_turns` 问题时学到的：Claude Haiku 5.5 这类会保留 thinking 的模型，前缀一改，之前的 thinking 块会被 API 拒绝；前缀变了 prompt cache 也会失效。它和「只追加的事件日志」是同一个思路，一条管记录，一条管发给模型的内容。开发规则另见 `AGENTS.md`（提交 1905362） |
| 2026-11-30 | 阶段 0 完成，M0 达成 | 笔记第 0 篇写完，去掉了「写作中」（笔记仓库 0ab306d、32780bc）；第 1 篇的两个遗留问题都修了，并用真实模型验证过：transcript 记录每轮的停止原因和用量，到 `max_turns` 时最后一轮用 `tool_choice: none` 加一条追加的 system 提示，让模型给阶段性答复，另外修了同一批工具调用里「读、写、读」的顺序问题；路线图 1.2 的三个问题已用自己的话回答（136c26a）。Wippen 的 `prototype/` 没改，仍是标签 `harness-note-01`；带到 Wippen 的三条规则写进了 `AGENTS.md`（1905362） |
| 2026-11-30 | 适配层按协议分三个：Anthropic Messages；OpenAI Chat Completions，给 DeepSeek、GLM、Kimi 这类兼容平台用；OpenAI Responses，给 OpenAI 自家的模型用。阶段 1 做 Anthropic Messages 和 OpenAI Responses 两个，Chat Completions 挪到阶段 2，和平台预设一起做。OpenAI 学习用 `gpt-6.2-sol`，Anthropic 仍用 `claude-haiku-5-5` | 我的原话：「按这个定」。2026-11-30 查 OpenAI 官方文档：迁移指南（developers.openai.com/api/docs/guides/migrate-to-responses）说 Chat Completions 仍然支持，但新项目推荐 Responses，并且从 GPT-5.4 起 Chat Completions 只在 reasoning_effort 为 none 时支持工具调用；`gpt-6.2-sol` 的模型页说 API 拒绝 reasoning effort 为 none 的请求，所以它在 Chat Completions 里用不了工具，agent 必须走 Responses（这一条是从两段文字推出来的；函数调用指南只对 GPT-6.1 Sol 明说工具调用需要 Responses）；`gpt-6.1-terra` 的模型页直接写着工具调用需要 Responses。模型总览把这一代从上到下排成 Astra、Sol、Terra、Luna，Sol 定位是日常工作的首选，选型指南说大多数场景从 Sol 加 medium effort 开始；没有 6.2 版的 Terra。定价页的标准价（每 1M token）：`gpt-6.2-sol` 输入 $2、缓存命中 $0.10、输出 $10。Responses 的无状态用法（`store: false`）是把之前的输出项原样重发，包括带 `encrypted_content` 的 reasoning 项，改动之前的历史可能让这段 reasoning 被丢掉，和「发给模型的内容只追加、不修改」是同一条原则；两套 API 的 `tool_choice` 都有 `none`，`max_turns` 的规则可以照搬。阶段 1 先做 Responses，是因为 M1 要求每个适配层都用真实模型跑通，手上正好有 Anthropic 和 OpenAI 两家，两种完全不同的协议也足以检验内核有没有绑定某一家 |
| 2026-11-30 | 和开源 harness 对比（包括稳健性对比）时，模型用 `claude-haiku-5-5` 或 `claude-sonnet-5-5`，二选一；一份报告里所有 harness 用同一个模型 | 我的原话：「用 claude-haiku-5-5 或者 Sonnet 5.5 两者皆可」。比的是 harness，模型必须固定，否则差异分不清是谁造成的 |
| 2026-11-30 | 阶段 1 的两个适配层使用官方 Python SDK，两边都设 `max_retries=0`。先保留 SDK，要不要换成自己发 HTTP 请求由 [issue #7](https://github.com/Sumire-no-kai/Wippen/issues/7) 跟踪 | 我的原话：「等到后面确实发现 sdk 不是很好那再换」。SDK 主要影响启动时间：2026-11-30 在本机各启动 5 个进程取中位数，导入 SDK 并创建客户端，Anthropic 377.5 ms，OpenAI 217.7 ms；`wippen --help` 39.3 ms（见 [core-walkthrough.md](core-walkthrough.md)）。每个请求里 SDK 本身的开销还没有量过。关掉 SDK 的自动重试，是为了把重试留给错误恢复阶段由 Wippen 自己做，每次重试都记进事件日志 |
| 2026-11-30 | 每轮耗时拆成四项：生成、工具、上下文 API、本地 harness（原来是三项） | 我的原话：「你说 ok 那可以了」。token 计数和原生压缩要走网络往返，算进 harness 时间会高估 Python 本身的开销，所以把它们单列成「上下文 API」 |
| 2026-11-30 | 阶段 1 由两个适配层各自持有原生历史 | 我的原话：「可以，那就没问题」。内核只认 `ToolCall`、`ToolResult`、`ModelReply`，不读任何协议字段；两个适配层都有测试，检查下一次请求的开头和上一次发出的完全一致 |
| 2026-11-30 | 统一的内核消息格式不再放到阶段 4，挪到阶段 2 开头、写 Chat Completions 适配层之前，由我亲手设计 | 我的原话：「好，那就挪过去」。第三个适配层从一开始就接统一格式；到时候要改的只有现在这两个适配层；阶段 4 的会话恢复和分叉重跑都建在它上面 |
| 2026-11-30 | 事件日志每条记录有哪些字段，从阶段 1 挪到阶段 2 开头，和统一的内核消息格式一起由我亲手设计。阶段 1 的事件日志先用临时格式，每条记录带 `version: 0`，以后的格式靠这个字段和旧日志区分 | 我的原话：「行，那就先挪过去吧」。日志要记下对话内容，记的就是统一消息格式，所以两样要一起设计；会话恢复、分叉重跑和回放都要从日志重建请求，也离不开这个格式。M1 的耗时数据用 v0 记录，不受影响 |
| 2026-12-01 | 采用统一的内核消息格式和 v1 事件日志：内核持有 `Conversation`，消息分 `UserMessage`、`AssistantMessage`、`ToolMessage` 三种；协议原生内容放在带协议名的 `NativeContent` 里，交给别的协议时在发请求前报错。事件日志升到 `version: 1`，新增 `model.started` 事件，`model.finished` 里原来的 text、calls、continuation 合并成一个 `message` 字段。字段和样例见 [session-format.md](session-format.md) | 我的原话：「可以，PR 9 我看了，就那么做即可，遇到问题再改」。原定由我亲手设计，实际初稿是写代码的 agent 在 [PR #9](https://github.com/Sumire-no-kai/Wippen/pull/9) 里写的，我审阅后采用 |
| 2026-12-01 | 首批内置的 Chat Completions 平台预设是 DeepSeek 和 Kimi，GLM 暂不加 | 我交给开发会话决定，原话：「这个你该修改就修改就行了」。2026-12-01 查官方文档：DeepSeek 写明支持 `tool_choice: "none"`、流式工具调用和流式用量；Kimi 写明支持流式用量，但文档原文里没找到 `tool_choice: "none"`，要等真实调用确认；Z.ai（GLM）的 `tool_choice` 只列了 `auto`，也没写流式用量在哪里。到轮数上限时最后一轮要靠 `none` 关掉工具，所以 GLM 等它的文档补上再加。Chat Completions 适配层已在 PR #9 实现，DeepSeek 和 Kimi 还没用真实 key 跑过，只做过模拟测试 |
| 2026-12-01 | 阶段 1 完成，M1 达成 | 我的原话：「阶段 1 已完成」 |
| 2026-12-01 | 阶段 2 的交互界面（TUI）由另一个开发会话做；其余开发任务列成[阶段 2 的开发清单](stage-2-tasks.md)，交给 GPT 照着开发，每个 PR 提交前先自己 review 一遍。工具调度和旧图片清理这两个决策函数仍由我亲手写 | 我的原话：「tui 做好以后的阶段 2 的所有开发任务列一个清单，交给 GPT 开发……让 GPT 先自己检查一遍」。清单只规定做什么和验收条件，计划里的决定不因清单改变 |
| 2026-12-01 | 阶段 2 的交互界面先做逐行 REPL，不做全屏界面。全屏版侧栏里的上下文用量、四项耗时和待办，改放在底部一行状态里，也可以用 `/usage`、`/todo` 查看 | 我的原话：「逐行版本吧，先这么定着」。看过两种设计稿后定的：逐行版保留终端自己的滚动、搜索和复制，退出后记录还留在终端里，实现也简单不少 |
| 2026-12-01 | 交互界面里的 `/compact`（在两次用户输入之间压缩）作为阶段 2 的任务 15 加进开发清单。压缩后原样保留哪几条消息、给模型的提醒写什么，由我亲手写 | 我的原话：「要」。逐行 REPL 没做它，因为现有的压缩只在一批完整的工具结果之后发生，提醒也按第一条输入继续；在两次输入之间压缩，要重新决定保留什么、提醒什么，这属于清理和压缩的决策 |
| 2026-12-01 | 改品牌规范（[`docs/brand/README.md`](brand/README.md)「颜色」一节，提交 `1119ef3`）：命令行里用户要读的信息（模型、路径、数字、工具结果、命令说明）一律用终端默认前景色；ANSI 亮黑只用在横线、按键提示、占位文字、分隔点和步号上。补全菜单不再用 prompt_toolkit 自带的固定灰色背景，选中项用黄色 | 我在自己的终端里试用 REPL 时说「这个字体太不清楚了吧」，又说补全菜单的颜色「有点突兀」。亮黑的实际颜色由终端主题决定，在我的主题里离背景很近；规范里算的对比度只对乌木底（#121110）成立 |
| 2026-12-01 | 会话恢复从阶段 4 提前到阶段 2：`wippen --continue`、`wippen --resume` 和交互界面里的 `/resume`；只能用原来的协议和模型继续。从第 N 步分叉重跑仍留在阶段 4 | 我的原话：「可以，提前到阶段 2 吧」。原来放在阶段 4，是因为它依赖统一消息格式和事件日志，这两样阶段 2 已经做完；阶段 2 结束就开始日常试用，有了逐行 REPL 之后没有恢复会很不方便；分叉重跑要动检查点和文件回滚，所以仍留在阶段 4 |
