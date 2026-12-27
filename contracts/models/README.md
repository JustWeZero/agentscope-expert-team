# 固定模型调用、请求登记与工具回填

P1-11 发布预置定义，P1-13 接入原生专家。P1-20 为相同的会话历史增加 Responses 适配。网关按固定协议接收流式或非流式响应。依据[系统设计](../../02-Design.md)、[执行资格](../../docs/design/executor.md)、[AgentState](../../docs/decisions/agent-state.md)、[副作用边界](../../docs/decisions/operation.md)。

## 发布与调用范围

- 受信部署端以已核实的组织所有者身份向同组织目标成员 Scope 发布预置专家。每份分发都是该组织、空间、用户独立的资源版本，用户不能发布或改写预置项。本阶段只允许受信管理员发布预置项。个人连接导入留给 P1-20。部署动作不属于执行端或任务角色。连接的供应商、模型、模式和凭据版本联合固定，名称不作路由键。模型的 resource_version.binding_ref 引用部署配置，配置指纹覆盖范围、供应商、模型、端点、模式和凭据版本引用，并以部署注入的高熵密钥计算 HMAC-SHA256，防同版本静默换钥。专家的 binding_ref 唯一标识绑定，内容摘要覆盖原生定义、模型版本与配置指纹。变更需另发版本。停用连接、撤销分发、撤销专家版本互相独立且不可恢复旧版本。
- 部署配置仅在网关内可见。凭据代理按范围、配置 UUID、指纹、凭据版本解析，长期密钥通过部署方的版本化只读注入获得，调用方不能传入路径、地址、密钥或模型。凭据变更必须分配新引用。仅真实模式允许使用真实凭据及 HTTPS。受控模式只接受固定回环服务和合成凭据。确定性模式无 HTTP 和凭据。各自建立独立网关实例，运行期模式绝不自动切换。
- 调用输入来自受信平台。独立认证的 holder 与现有 Ticket 经 execution 做发送前、交付前核验。只认已启动的 Sandbox，锁定本 Scope、任务、尝试、租约、修订、停止代次、发布版和当前授权。在事务外执行唯一一次调用。平台按 Scope、task_id、revision_no、call_path、request_no 唯一登记请求 UUID。step_no 只定位可恢复步骤。尝试号、租约代次变化不产生第二次资格。正在发送、未知、残缺、取消和已结束记录都不得自动重发。HTTP 等待期间撤权不承诺撤销已发请求，终态交付须复核。流片段只供暂态展示，不可作为可交付结果、步骤完成事件或工具执行权。
- 请求 UUID 与供应商 HTTP 请求号、流生成 ID、工具调用 ID、外部逻辑操作号及回执各自独立。平台调用账本记录模式、请求号、资格与结果、用量及时间，不存输入输出、端点、凭据或原始错误。对端 ID 仅保留受限字符并防凭据反射。删除任务级联移除其调用记录。步骤正文归 P1-12，任务结果归平台事务。登记后进程死亡或数据库失败可留在发送中，保守地视为结果未知。

## 固定端点与 Chat Completions 选项

部署方把批准的 HTTPS Base URL 交给 [model_endpoint](../../app/models/broker.py)。例如 `https://models.example.org/api/v1/` 按协议对应 `/api/v1/chat/completions` 或 `/api/v1/responses`。凭据使用独立的 SecretStr 和版本 UUID。Model ID 按原文发送和校验。Broker 的 `allowed_bases` 是另外注入的精确名单，未列出的地址拒绝。缺省解析器要求解析到的全部 IP 均为公网单播，固定首个地址并按原主机名检查证书。部署可为两种协议和验证流程注入相同的地址策略。拒绝 URL 内凭据、查询、片段、路径跳转和重定向。固定的 DeepSeek 官方地址单列。为授权的本机实验另设 `local-vllm`，只允许显式配置的单个非特权端口与 `http://127.0.0.1:<port>/v1` 下相应的协议端点。禁止以用户请求覆盖部署地址。

| 绑定配置 | 请求 | 完成要求 |
|---|---|---|
| stream 和 include_usage 均开启，沿用旧签名 | stream=true，stream_options.include_usage=true | SSE 终帧及 [DONE]，用量可缺 |
| 仅开启 stream | 省略 stream_options | 同上 |
| 两者均关闭 | stream=false，省略 stream_options | 单个 JSON 文档，唯一 assistant 消息和有效 finish_reason |

选项更改会改变签名。可选参数被拒绝后保留原失败，不自动删参重试。仅 DeepSeek 发送 thinking。JSON 与 SSE 共用生成号、模型、工具参数和用量校验。JSON 的首帧计到读完整个响应体。旧版 Completions 的 prompt/text 结构不支持。[Chat 兼容证据](../../tests/P1-13/compat/README.md)

## Responses 与连接验证

连接固定 `protocol`、`stream`、温度、输出上限与推理强度。缺省参数的 Chat 保持旧指纹。Responses 关闭 `include_usage`，请求传 `store=false` 和完整 `input`，工具声明将 `name`、`description` 和 `parameters` 放在 function 项顶层。正文与调用可同时出现。以 `function_call.call_id` 配对 `function_call_output.call_id`，流分片的 `item_id` 单独归属于输出项。[适配器](../../app/models/responses.py)核对生成号、模型、输出序号、文本和参数分片、完成项与 `response.completed` 中的全量输出。非流式要求 JSON 中 `status=completed`。失败、截断、缺终帧和调用错配均停止。两协议不自动互换。

[连接验证](../../app/models/protocol.py)发送固定的只读声明。首次回答必须恰好调用指定字段一次。验证器生成八位随机测试编号，原样携带调用和配对结果继续，核对第二次回复只有该编号。每次发送前后都重查权限。验证使用独立请求号，不计入用户任务账本。[回环及任务证据](../../tests/P1-20/protocol/README.md)

## 流与失败

AgentScope 2.0.13 公开接口 ChatModelBase、OpenAIChatModel、ChatResponse、FinishedReason、ChatUsage、TextBlock、ToolCallBlock。ChatResponse.is_last 为真时表示累计内容。默认 finished_reason 为 COMPLETED，长度截断、过滤与中断须分别识别。usage=None 表示未知，不能补零。工具调用 id 与名称保持一致，input 为 JSON 字符串，按 index 拼接并检查对象完整性。网关保留通过校验的调用块，执行权由受信驱动逐次核验。

[本地实测](../../tests/P1-11/probe.jsonl)中缺 finish_reason 出现 EOFError，有 stop 但缺 [DONE] 则仍然给出完成帧。OpenAIChatModel 默认 max_retries=3，SDK 有独立重试，ChatModelBase 对正常迭代结束可自行合成最后一帧，取消也可能返回 INTERRUPTED。故网关在 HTTP 层关闭代理继承、重试和重定向，直接校验供应商 SSE 后再产生公开 ChatResponse。Chat 流只接受同一生成号、同一模型、单个 choice、明确 stop 或 tool_calls、匹配的完整内容、可选尾部用量和 [DONE]。HTTP 200 或 EOF 单独不能确认完成。异常帧、拒答、长度截断、过滤、取消、超时、断流及不确定发送均不得给出成功终帧。请求有总时限。用量缺失时可成功但记为未知。

参考 CubePlex ccf8a6da2 的 backend/tests/unit/llm/test_model_preset_resolver.py 保留联合标识与坏引用拒绝，禁止其默认与候补链。参考 CubeLoop b7f9e6ef0 的 cubeloop/providers/openai.py 按工具索引拼接，不采用缺计数补零。未运行参考平台。


## 平台内部接口

1. 从部署端注入 Broker，按配置 UUID 固定 Connection 及 SecretStr。DeepSeek 官方路由固定，thinking 关闭。其他路由须由部署方显式授权。发布、执行需解析同一固定配置。不要把此对象、连接串或原始 HTTP 异常传进 Sandbox 或日志。用部署权限连接调用 [publish](../../app/catalog/presets/__init__.py)，返回 Expert。用独立身份系统验证过的管理员 Scope 作为 actor。角色权限变更在发布时按库中 is_owner 重查。成员只能拿 resource_id 和 version 提交任务。
2. [Gateway.call](../../app/models/gateway.py) 接受独占的受信平台数据库连接、认证 holder、Ticket、[Prompt](./__init__.py)、同步流回调。平台固定正整数 step_no 和 request_no、调用路径 call_path、用途 purpose 及可选 retry_of。历史问答冻结为元组。有效输入按 message、history、effort、summary、purpose 的规范 JSON 计算 SHA-256。有工具时另计 tools 和 exchanges，二者均空沿用 0013 摘要。compact 由 purpose 推导。用户、模型和容器均不能指定登记信息。Result.mode 独立标识 live、controlled、deterministic。只有 outcome 为 completed 且 response.is_last 为真才得到本次模型候选结果。异步取消向调用方传播 CancelledError。普通失败返回固定错误码，response 为空。超时、断流、取消及 5xx 等均不能推断未计费。同一意图原样重放返回原 request_id 与 already_registered。输入或用途不符返回 ledger_conflict。两者均不返回模型正文。
3. 正文和思考回调分别交付暂态文本增量。累计正文、工具块与用量仅出现在通过完整校验并完成账本提交的终帧。相同前缀的潜在凭据片段暂缓交付。回调不得执行外部副作用。返回工具块不代表工具授权。平台后续须核对工具候选、参数和回填身份。
4. [0007](../../db/migrations/0007_models.sql) 和 [0013](../../db/migrations/0013_requests.sql) 复用 resource_version、task、attempt 和租约事务。校验模型授权时锁定绑定及两个发布版。模型调用固定到任务自身绑定。已完成的根路径步骤禁止重新调用，未完成的模型账目阻止同一根路径步骤发布。模型停用或撤权拒绝登记步骤、发布清单、登记外部操作或首次发送，已发的操作仍可核实。未接模型的旧协议不产生虚拟绑定。
5. 无工具专家保留 P1-13 的 `tool_denied` 路径。P1-15b 为已授权的固定只读工具接通下述往返。平台按 P1-12 登记步骤、调用网关、保存结果、上传和发布。若账本已完成但结果正文未持久化，不能据此重建正文或自动重发。用户提示按固定错误归类，模型或预置分发失效联系管理员另发版本，配置或凭据丢失联系部署方恢复原配置，权限变化重新鉴权，未知请求按网关号核对对端记录。

P1-14 的本机 Qwen 绑定 2,048 Token 窗口。用同一授权回环端点的 /tokenize 测量下一轮实际输入，计数不产生推理。达到 70% 且有完整历史时，以同一绑定生成增量摘要，尽量保留最近一轮原文。每段摘要独立登记并封存，原问题随后在下一步推理。每个调用均复核租约、授权和凭据。失败或取消不发布摘要，不重发或改用其他模型。

## 请求身份与计量

`initial` 指本任务首次推理，`continuation` 指工具后继续推理，`summary` 指上下文摘要。技术重试沿用原用途和步骤，用新序号和 `retry_of` 指向原号。当前只允许网关在发起 HTTP 前确知取凭据失败时显式登记后继。任何收到响应、调用中断、超时、取消或结果未知都不满足该条件。禁用自动重试。

`request_id` 由平台数据库生成，作为 X-Client-Request-Id 发送。网关记录供应商请求号、生成号、用量和候选摘要。单文本沿用正文 UTF-8 字节的 SHA-256。有声明且返回工具时，对 `tool_calls`、一个零字节及完整 assistant 消息的规范 JSON 依次合并计算 SHA-256。正文缺省时 content 为 null。保留原参数字符串及顺序，忽略框架时间戳。未声明工具的意外调用不产生可封存摘要。账本不存正文。最终答复引用已封存的非摘要请求，窗口占用只读该请求。本轮和累计用量包含所有已报告的摘要与推理，不受当前租约限制。详见[数据库约束](../../docs/design/database.md#请求步骤与用量)和[验证记录](../../tests/P1-15/README.md)。

## 工具声明与回填

[消息结构](chat.py)与[网关校验](../../app/models/gateway.py)沿用固定连接、终帧校验和不自动重发规则。请求号、用途和最终答复按[增量迁移](../../docs/design/database.md#多步请求与事件的增量迁移)登记。以下是内部消息约定，Responses 按上文映射。

| 时点 | 受信网关构造或核对的内容 |
|---|---|
| 发起 | 平台为 `Prompt.tools` 提供有序 function 声明，含名称、说明和 object 参数约束。登记前用 [check_prompt](../../app/tools/__init__.py) 重查绑定与当前可见集，`chat_payload` 仅在非空时发送 tools。请求方不得自行传工具或端点 |
| 收流 | 按序号拼接参数分片，核对生成 ID、名称、序号连续性、调用 ID 唯一性、完整 JSON 对象和协议终帧。拒绝重复键、非有限数值和本轮已回填的调用 ID。正文可与调用共存。错配、截断、过滤或缺帧均不能执行。参数类型和业务授权交给[执行器](../../docs/design/executor.md#同一任务内调用工具)逐项判定 |
| 继续 | 本轮 user 后追加 `Prompt.exchanges`。保留原 `assistant.tool_calls`，每项按原序追加一条 `role=tool` 消息，用 `tool_call_id` 匹配原 ID。错误也须配对。拒绝孤立、错序或缺失的结果。模型输入与可见历史分别构造 |
| 发现 | P1-22 区分预加载和延迟发现。首次只给延迟项的授权目录，命中后才读取 Skill 正文或加载工具定义。每个请求前刷新可见集，停用、指纹变化或撤权使缓存失效。执行前再核验，禁止自动跟随新版 |

### 运行中的上下文

每次推理前都要计入指令、历史、工具定义、调用与结果、当前问题及输出预留。本机 vLLM 使用同一模型和模板的 `/tokenize`，两种协议均传入等价的 messages、tools 和模板参数。其他 Responses 连接按实际 input 与 tools 的紧凑 JSON 字节估算。其余 Chat 连接沿用普通消息字节估算，工具声明和往返消息按紧凑 JSON 的 UTF-8 字节数另计，估算仅用于窗口判断。摘要预留 256，普通输出预留 64，low、medium、high 分别预留 128、256、448。即使未达 70% 软阈值也要核对剩余容量。

P1-15b 只压缩较早的完整可见问答。摘要请求不声明工具，不读取本轮 exchanges。压缩后把本轮原始调用与结果整组保留再计量。无法容纳时以 `context_full` 阻断，禁止截断或丢掉其中一项。[受控单测](../../tests/P1-15/b/test_model.py)覆盖配对、失败和压缩边界。

任务内摘要随步骤保存。可复用的会话摘要只来自用户可见问答，随最终答复提交。原始参数、内部回执、思考文本及敏感字段不能进入会话摘要、历史或搜索。摘要失败保留原文，重新计量仍超限则以 `context_full` 阻断。请求结果未知时遵守原调用核实规则。P3-11 增加分级后台压缩，并按来源版本、摘要版本和输入水位拒绝过时结果。

## 空间模型绑定的计划扩展

[P1-25](../../04-Development-Plan.md#p1-25-空间模型接入中心)复用 P1-20 的验证流程。管理员在公共空间登记并发布统一模型，现有和新加入的有效成员都能看到并使用。普通用户发布的模型仅在本人个人空间可见和可用。公共空间、其他共享空间及其他个人空间的目录、按 ID 查询、草稿绑定和执行都不得引用该个人模型。在公共或其他共享空间，个人草稿与空间定义只可选择本空间的共享模型或获授权的预置模型。平台按[成员引用](../../docs/design/database.md#空间资源和成员引用)解析当前调用人、来源版本、固定路由和凭据版本。成员无需取得提供方密钥。

网关在请求、工具后推理、摘要和接管时复查成员资格、空间状态、模型和定义版本。撤销后拒绝新发送，禁止回落到同名个人或预置模型。账本关联实际调用人和空间模型版本，同一请求只计一次。连接维护人不继承成员的历史或上下文权限。
