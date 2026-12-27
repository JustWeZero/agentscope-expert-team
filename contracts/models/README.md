# P1-11 固定模型调用契约 v1

本项止于受信平台内的模型网关、预置定义和独立请求。只实现 Chat Completions 的单轮流式调用。P1-13 负责接入角色推理，P1-19、20 负责资源管理、用户导入、工具往返和更多协议。依据[系统设计](../../02-Design.md)、[执行资格](../../docs/design/executor.md)、[AgentState](../../docs/decisions/agent-state.md)、[副作用边界](../../docs/decisions/operation.md)。

## 发布与调用范围

- 受信部署端以已核实的组织所有者身份向同组织目标成员 Scope 发布预置专家。每份分发都是该组织、空间、用户独立的资源版本，用户不能发布或改写预置项。本阶段只允许受信管理员发布预置项。个人连接导入留给 P1-20。部署动作不属于执行端或任务角色。连接的供应商、模型、模式和凭据版本联合固定，名称不作路由键。模型的 resource_version.binding_ref 引用部署配置，配置指纹覆盖范围、供应商、模型、端点、模式和凭据版本引用，并以部署注入的高熵密钥计算 HMAC-SHA256，防同版本静默换钥。专家的 binding_ref 唯一标识绑定，内容摘要覆盖原生定义、模型版本与配置指纹。变更需另发版本。停用连接、撤销分发、撤销专家版本互相独立且不可恢复旧版本。
- 部署配置仅在网关内可见。凭据代理按范围、配置 UUID、指纹、凭据版本解析，长期密钥通过部署方的版本化只读注入获得，调用方不能传入路径、地址、密钥或模型。凭据变更必须分配新引用。仅真实模式允许使用真实凭据及 HTTPS。受控模式只接受固定回环服务和合成凭据。确定性模式无 HTTP 和凭据。各自建立独立网关实例，运行期模式绝不自动切换。
- 调用输入来自受信平台。独立认证的 holder 与现有 Ticket 经 execution 做发送前、交付前核验。只认已启动的 Sandbox，锁定本 Scope、任务、尝试、租约、修订、停止代次、发布版和当前授权。在事务外执行唯一一次调用。平台为直接任务根路径分配稳定 step_no，按 Scope、task_id、step_no 唯一保留发送资格，生成网关请求 UUID。尝试号、租约代次变化不产生第二次资格。正在发送、未知、残缺、取消和已结束记录都不得自动重发。HTTP 等待期间撤权不承诺撤销已发请求，终态交付须复核。流片段只供暂态展示，不可作为可交付结果、步骤完成事件或工具执行权。
- 请求 UUID 与供应商 HTTP 请求号、流生成 ID、工具调用 ID、外部逻辑操作号及回执各自独立。平台调用账本记录模式、请求号、资格与结果、用量及时间，不存输入输出、端点、凭据或原始错误。对端 ID 仅保留受限字符并防凭据反射。删除任务级联移除其调用记录。步骤正文归 P1-12，任务结果归平台事务。登记后进程死亡或数据库失败可留在发送中，保守地视为结果未知。

## 流与失败

AgentScope 2.0.13 公开接口 ChatModelBase、OpenAIChatModel、ChatResponse、FinishedReason、ChatUsage、TextBlock、ToolCallBlock。ChatResponse.is_last 为真时表示累计内容。默认 finished_reason 为 COMPLETED，长度截断、过滤与中断须分别识别。usage=None 表示未知，不能补零。工具调用 id 与名称保持一致，input 为 JSON 字符串，按 index 拼接并检查对象完整性。保留合法调用块只供解析，不执行工具。

[本地实测](../../tests/P1-11/probe.jsonl)中缺 finish_reason 出现 EOFError，有 stop 但缺 [DONE] 则仍然给出完成帧。OpenAIChatModel 默认 max_retries=3，SDK 有独立重试，ChatModelBase 对正常迭代结束可自行合成最后一帧，取消也可能返回 INTERRUPTED。故网关在 HTTP 层关闭代理继承、重试和重定向，直接校验供应商 SSE 后再产生公开 ChatResponse。只接受同一生成号、同一模型、单个 choice、明确 stop 或 tool_calls、匹配的完整内容、可选尾部用量和 [DONE]。HTTP 200 或 EOF 单独不能确认完成。异常帧、拒答、长度截断、过滤、取消、超时、断流及不确定发送均不得给出成功终帧。请求有总时限。用量缺失时可成功但记为未知。

参考 CubePlex ccf8a6da2 的 backend/tests/unit/llm/test_model_preset_resolver.py 保留联合标识与坏引用拒绝，禁止其默认与候补链。参考 CubeLoop b7f9e6ef0 的 cubeloop/providers/openai.py 按工具索引拼接，不采用缺计数补零。未运行参考平台。


## 平台内部接口

1. 从部署端注入 Broker，按配置 UUID 固定 Connection 及 SecretStr。真实模式本期仅允许 DeepSeek 官方 Chat Completions，thinking 关闭。发布、执行需解析同一固定配置。不要把此对象、连接串或原始 HTTP 异常传进 Sandbox 或日志。用部署权限连接调用 [publish](../../app/catalog/presets/__init__.py)，返回 Expert。用独立身份系统验证过的管理员 Scope 作为 actor。角色权限变更在发布时按库中 is_owner 重查。成员只能拿 resource_id 和 version 提交任务。
2. [Gateway.call](../../app/models/gateway.py) 接受独占的受信平台数据库连接、认证 holder、Ticket、[Prompt](./__init__.py)、同步流回调。Prompt 只有根路径的正整数 step_no 与单条 message。step_no 由平台确定，不能将其开放给用户或模型以绕开去重。Result.mode 独立标识 live、controlled、deterministic。只有 outcome 为 completed 且 response.is_last 为真才得到本次模型候选结果。异步取消向调用方传播 CancelledError。普通失败返回固定错误码，response 为空。超时、断流、取消及 5xx 等均不能推断未计费。重入同一步只返回 already_registered。
3. 回调只交付暂态文本增量。累计正文、工具块与用量仅出现在通过完整校验并完成账本提交的终帧。相同前缀的潜在凭据片段暂缓交付。回调不得执行外部副作用。返回工具块不代表工具授权。平台后续须核对工具候选、参数和回填身份。
4. [0007](../../db/migrations/0007_models.sql) 复用 resource_version、task、attempt 和租约事务。校验模型授权时锁定绑定及两个发布版。模型调用固定到任务自身绑定。已完成的根路径步骤禁止重新调用，未完成的模型账目阻止同一根路径步骤发布。模型停用或撤权拒绝登记步骤、发布清单、登记外部操作或首次发送，已发的操作仍可核实。未接模型的旧协议不产生虚拟绑定。
5. 本阶段使用独立请求验证，不运行 Agent 或执行工具。P1-13 接入时由平台按 P1-12 登记步骤、调用网关、保留已返回结果、上传和发布。若账本已完成但结果正文未持久化，不能据此重建正文或自动重发。用户提示按固定错误归类，模型或预置分发失效联系管理员另发版本，配置或凭据丢失联系部署方恢复原配置，权限变化重新鉴权，未知请求按网关号核对对端记录。
