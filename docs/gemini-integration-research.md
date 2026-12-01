# Gemini 接入方式调研

查阅日期为 2026-12-01。本文区分用 AI Studio API key 调用的 Gemini Developer API 与使用项目和身份授权的 Gemini Enterprise Agent Platform。两者发布的 OpenAI 兼容说明分别对应自己的端点。

## OpenAI 兼容端点

| 检查项 | 官方文档的证据 | Wippen 接入前要核实的行为 |
|---|---|---|
| 工具调用 | Developer API 的 Chat Completions 指南给出 `tools` 与 `tool_choice: "auto"` 的函数调用请求。Cloud 参考另列函数参数的 OpenAPI 子集。[Developer API 兼容指南](https://aistudio.google.com/docs/openai#function-calling) · [Cloud 参数参考](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/migrate/openai/overview) | 确认现有工具 schema 能用于选定模型，并以同一个 call ID 完成结果回传。 |
| 流式工具调用 | Developer API 兼容指南确认 `stream: true`；Cloud 示例明确展示使用 Google 扩展 `stream_function_call_arguments` 分段返回函数参数，也展示 `delta.tool_calls` 中的签名。[Developer API 兼容指南](https://aistudio.google.com/docs/openai) · [Cloud 流式示例](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/migrate/openai/examples#use-stream_function_call_arguments) | Developer API 是否提供相同的扩展、工具参数如何分片、结束块的顺序，需要在目标 API 和模型上复测。 |
| 流式用量 | Developer API 兼容指南给出 `stream_options: {"include_usage": true}`，并读取 `chunk.usage`。[流式用量示例](https://aistudio.google.com/docs/openai#extra-body-example) | 确认带工具的终止轮会返回可计入预算的 `usage.total_tokens` 及块的位置。Wippen 在收到它之前不会派发待执行工具。 |
| 最后一轮禁用工具 | Cloud 参考将 `none` 列为 `tool_choice` 合法值。Developer API 指南的工具调用示例只给出 `auto`。[Cloud 参数参考](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/migrate/openai/overview) · [Developer API 工具示例](https://aistudio.google.com/docs/openai#function-calling) | 在目标 Developer API 调用中保留原工具定义，设置 `tool_choice: "none"`，确认它允许正常总结且不给出工具调用。 |
| 思考续接 | Cloud 指南展示 `tool_calls[].extra_content.google.thought_signature`。符合文档的 Gemini 3 及以上模型调用需原样回传本轮所需的签名，缺失可返回 400。Developer API 兼容指南描述 `reasoning_effort` 和思考配置，但没有给出这一签名字段的端点契约。[Cloud 思考签名](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/thinking/thought-signatures) · [Developer API 思考配置](https://aistudio.google.com/docs/openai) | 验证流中的签名位置、原调用 ID 和所有签名的回传。Wippen 当前的 Chat Completions 组装器只重建调用 ID、类型、函数名和参数，不保存每个调用的额外签名字段。 |

兼容方案可以复用现有 OpenAI SDK、SSE 解析和工具结果路径。若目标端点验证通过，最小改动是让适配层保留经过核实的 Google 原生扩展，并用两轮及并行工具用例钉住签名与 ID。仅增加预设地址会跳过这些协议差异。Developer API 兼容层仍标注为 beta。[Wippen 的 Chat Completions 适配层](../wippen/chat_completions.py) · [兼容层限制](https://aistudio.google.com/docs/openai#current-limitations)

## Gemini 原生接口

Google 推荐新项目使用 Interactions API，`generateContent` 仍受支持。Interactions 流中单独记录函数调用、参数增量与思考签名，完成事件带用量，原生的函数选择模式也支持 `none`。可以用 `store: false` 由本地持有完整历史，将收到的原生 `thought` 步骤和工具 ID 按顺序回传。默认服务器持久化方案通过 `previous_interaction_id` 续接，会让仅凭 Wippen 的本地记录无法独立恢复那部分历史。选择原生接口需要单独适配请求与流事件，增加 Google SDK 或维护 HTTP 传输，并为用量、并行调用、停止原因和回放分别写测试。核心工具执行和预算检查仍可复用。[Interactions 概览](https://aistudio.google.com/docs/interactions-overview) · [原生流式事件](https://aistudio.google.com/docs/streaming) · [原生函数选择](https://aistudio.google.com/docs/function-calling#function_calling_modes) · [无状态思考回传](https://aistudio.google.com/docs/thinking#stateless-mode)

建议把**无状态 Interactions**作为需要正式支持思考续接时的首选。若作者希望先用更少改动试通文本与只读工具，可先授权一个 Developer API 兼容端点的 smoke test，再决定是否复用现有适配层。这个测试要同时通过工具参数聚合、签名原样往返、终止用量和最后一轮 `none` 四个检查。端点能力来自文档，本次未调用模型，也未改变项目计划。
