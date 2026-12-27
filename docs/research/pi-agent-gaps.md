# 对照 Pi Agent 的原生专家运行缺口

**P1-15b 已验证同一任务内的固定同步只读查询。** [测试记录](../../tests/P1-15/b/README.md)覆盖正式 Chat Completions 请求、AgentScope 外部事件、逐次授权、结果触发压缩与唯一答复。默认无工具专家仍拒绝调用。本文保留调研时的原始对照，销毁恢复和个人工具仍按开发计划推进。

[开发计划](../../04-Development-Plan.md)已安排销毁后恢复、模型工具往返、MCP 与 Skill 接入和预授权。建议把分散在 P1-15、P1-20、P1-22 和 P3-02 的要求用同一场景串起来。先用固定的只读测试工具，按原前置条件接入个人工具。补充规格时，优先明确步骤编号、回合收尾、同批调用顺序和大结果处理。

PI 编号仅供本文拆分任务。P、X、G 编号沿用开发计划和[验收清单](../../03-Parity.md)。下文的排期和用例均为建议。

| 建议顺序 | 交付给用户的能力 | 对应条目 |
|---|---|---|
| 先做，随 P1-15 联调 | 专家用一个受控只读工具取得答案。销毁执行环境后仍可用原结果继续 | PI-01 至 PI-05 |
| P1 接入真实工具时 | 能处理同批调用、错误、长输出和取消。刷新后能看出专家在等什么 | PI-06 至 PI-10 |
| 随已有计划验收 | 在途补充与排队追问、定向补答、安全重试、文件操作、用量归集 | PI-11 至 PI-15 |
| 按场景选做 | 从历史另开、手动整理上下文、复用项目指令 | PI-16 至 PI-18 |

## 调研范围和现状

本地基线为 2026-12-27 的 `40d5b7d` 加工作区中的 P1-13、P1-14。按[计划记录](../../04-Development-Plan.md#当前进度)，两项已有本机模型技术验收，P1-14 仍待交互审阅。本次用合成分片运行了真实解析器和执行器的工具拒绝分支，替代了模型、存储和执行池等外部依赖。另复跑了[页面事件测试](../../tests/P1-14/stream.mjs)。未启动 Pi 或重跑真实模型、数据库与对象存储联测。

对照对象为 [Pi v1.12.0](https://github.com/earendil-works/pi/releases/tag/v1.12.0)，提交 [`145f6b3`](https://github.com/earendil-works/pi/commit/145f6b3a1f9239e82e587ad60a17290227ae1b55)。主要对照 [pi-agent-core 的主循环][loop]。模型协议参考 [pi-ai][schema]，会话、压缩和工具接入参考 [pi-coding-agent][overview]。终端外观和快捷键不在比较范围内。

### 一次请求何时结束

Pi 的一个回合包含一次助手生成及其发起的工具调用。一次用户请求可以有多个这样的回合。本项目的[步骤](../../02-Design.md#25-sandbox-与逐步恢复)是可恢复的提交单位，模型请求、工具调用和文件操作各自有标识。一个 Pi 回合可以对应本项目多个步骤。

| 时点 | Pi 的运行行为 | 当前工程的正式路径 |
|---|---|---|
| 构造请求 | [准备当前消息和可用工具][prepare]，再转换成供应商输入 | [Prompt](../../contracts/models/__init__.py#L12-L18) 和 [chat_payload](../../app/models/gateway.py#L85-L126) 传指令、历史问答、摘要及本次文本。没有工具定义、助手调用记录和工具结果消息 |
| 模型要求查资料 | [校验参数、执行工具并生成对应结果][preflight] | [Stream](../../app/models/stream.py#L249-L268) 能还原 `ToolCallBlock`。[execute](../../app/runner/__init__.py#L117-L145) 只接收单个文本块，含工具块时拒绝 |
| 使用查询结果 | [把结果加入上下文][loop]，通常再请求模型。模型异常或取消时结束本次循环 | [容器内 Agent](../../deploy/runner/guest.py#L267-L308) 禁用工具，限定一次迭代。[候选校验](../../app/gateway/__init__.py#L28-L58)只接受用户和助手两条文本，保存的结果与待办为空 |
| 运行中用户补充 | [steer 和 followUp][queues] 分别在回合边界和自然收尾时处理 | [提交命令](../../app/tasks/commands.py#L190-L211)在同一会话仍有活动或等待目标时返回 `409 conversation_busy`。完成后追问会建新根任务 |
| 判断结束 | [会话层][settled]用 `agent_end` 表示一次底层运行结束。到 `agent_settled` 时才没有自动续跑 | [run_once](../../app/runner/__init__.py#L162-L179) 对仍有资格的非 `done` 返回值走失败发布。直接增加“等待工具”返回值会误报失败 |

### 已有能力可以复用

- [P1-11 模型网关](../../contracts/models/README.md)已有固定绑定、请求登记、流终帧校验和未知结果不重发。[兼容实验](../../tests/P1-13/compat/live.py#L52-L75)在测试中补入 `tools` 字段。[实测记录](../../tests/P1-13/compat/README.md#L54)显示参数已拼好，实际工具执行为零。
- [P1-01 原型](../decisions/agent-state.md#L49-L62)已复现同号旧回执、重复结果和工具代答问题的风险。[P1-12 的 State](../../app/checkpoints/payload.py#L21-L70)已有 AgentState、待办、结果、水位与等待版本校验。[联合实验](../../tests/P1-12/README.md#L131)已验证文件装入新 Sandbox。正式专家尚未串起这些环节。
- [P1-14 对话](../../tests/P1-14/README.md)已有流式正文、供应商返回的思考文本、思考强度、取消、断线重开、同专家追问、改名、删除、用量和续问时摘要。后文只列多步运行新增的工作。

## 先让一次工具调用走完

### PI-01 分开记录可恢复步骤和模型请求用途

P1-15a 已实现请求登记、封存和答复引用。P1-15b 已验证实际工具往返，P1-15c 仍需验证销毁后恢复。关联 P2-13、G06、X23。

原协议按步骤号区分首步答复和后续摘要。[0013](../../db/migrations/0013_requests.sql) 只在迁移时解释旧编号。新请求独立记录用途、逻辑序号、步骤和 UUID，技术重试另记原号。最终答复只引用已封存的非摘要请求。跨租约累计包含前代请求，窗口占用只取最终引用。

- [受控与本机证据](../../tests/P1-15/README.md)分别覆盖同任务三种用途、跨租约不重发和真实续问生成一段摘要。三种用途的受控测试未调用工具。
- 验收时构造恰好需要一段摘要、一次工具查询和一次后续回答的任务。三次模型请求均可追溯，只有一次计入摘要。接管后已完成的请求不重发，旧版单轮记录仍可读。

### PI-02 让模型看见可调用的工具

固定工具的 Chat Completions 路径已接通。关联 P1-20、P1-22、X06、X08。

- 参考 [Pi 的工具定义和参数校验][schema]。扩展 `Prompt` 与 `chat_payload`，按冻结版本和现行权限生成工具名称、说明及参数约束。保留助手发出的调用及相同调用 ID 的结果。将内部运行记录、模型输入和用户可见历史分别生成，遵守 [X32](../../03-Parity.md#L71)。
- 验收时检查正式网关的脱敏请求。首个请求只含授权工具，下一请求含原调用和对应结果。另测正文与调用共存、参数分片、错误 ID、缺终帧和长度截断。残缺调用执行次数为零。Chat Completions 先通，Responses 按 P1-20 单独验证。

### PI-03 在同一任务内执行工具并继续推理

固定同步只读调用已通过技术验证。关联 P1-15、P1-22、G06、X08。

- 按[原生执行设计](../../02-Design.md#33-原生执行和持久化等待)，由 Sandbox 内的 AgentScope 使用公开的 `Agent.reply_stream` 和外部工具事件。平台核对模型原始候选，提交含待办的检查点，再调度获准工具。本地工具在 Sandbox 中执行。结果持久化后，将匹配的回执交回 Agent。扩展[容器通信](../../app/sandbox/__main__.py#L40-L68)、[执行器](../../app/runner/__init__.py)和[候选校验](../../app/gateway/__init__.py)。
- 参考 [Pi 的回合收尾规则][finish]，让平台明确选择继续、等待、完成或失败。工具结果不能自行宣告业务成功。给原生专家设置可持久化的步数和时间上限，耗尽时说明停在哪一步。
- 验收时让只读工具返回提示词中没有的随机编号。一次查询成功且无需压缩时，应有两次推理、一次工具执行、一条引用正确编号的最终答复。模型反复提出相同调用时能按预算停止。无工具专家仍拒绝工具候选。

### PI-04 逐次授权并区分可纠正错误

已验证逐次鉴权、拒绝与错参修正。关联 P1-21、P1-22、P3-02、X31。

- 参考 [Pi 工具前后处理][hooks]。参数解析成功后再校验类型、对象、实际输入、发布版、目标限制和当前授权。权限不足直接拒绝。允许模型修正的参数错误或查无结果，返回带调用 ID 的受限错误信息。取消、失权和发送结果未知分别走平台的停止或核实路径。
- 验收时先传错只读查询的参数再改正，实际查询一次。工具已列出但执行前撤权、目标只读却要求写入、参数换成他人对象时，下游调用均为零。授权写入不新增确认框。

### PI-05 从已提交结果恢复

计划内，需把原型接入执行器。主验 P1-15、G06，未决写入联测 P3-09、G02。

- [Pi 的 continue()][continue] 可从用户输入或工具结果继续生成。本项目还要证明谁有权推进。按[检查点协议](../../app/checkpoints/__init__.py#L138-L215)恢复最新有效清单、文件、AgentState、结果、待办、水位和剩余额度。按任务、修订、尝试、子路径、`reply_id`、调用 ID 和来源核对回执。外部写入沿用[原操作号](../decisions/operation.md)。
- 验收保留 P1-15 的写文件、可计数工具、读取结果三步场景。工具结果提交后销毁 Sandbox 并重启，只有一个接管者能继续执行。重放同值不增加调用，冲突值和旧回合回执被拒绝。缺件、损坏或仅有“模型已完成”账目而丢失正文时阻断，禁止靠重发补正文。

## 接入真实工具时要补的行为

以下各项的“补规格”指已有相关目标，但计划尚未明确单个原生专家应如何处理该场景。

| 编号与状态 | 运行缺口与建议落点 | 能暴露错误的验收 |
|---|---|---|
| PI-06 同批工具的执行顺序，补规格 | [Pi 默认并行][batch]，可要求整批串行。P3-05 管的是主管派工。建议在 P1-22 的工具契约中另定批内规则。先支持串行，再让互不依赖的只读工具限并发执行。保留原始序号和调用 ID | 同一个工具先后收到 A、B 两次查询，B 先完成。界面可先显示 B，模型按 A、B 收到结果。取消时尚未开始的调用不启动。混合成败逐项保留，不能因一项要求结束就跳过另一项 |
| PI-07 工具结果分层和超长输出，补规格 | 参考 [Pi 结果类型][result] 和 [MCP 长文本处理][mcp]。P1-22 区分发给模型的受限内容、界面详情、机器可读结果和错误状态。大结果用 P2-07、P2-08 的版本引用保存，模型按需分段读 | 返回超过上下文窗口的日志。模型能看到截断提示并读到指定尾段。敏感字段不进入摘要、事件或用户历史。撤权后旧引用不可读。结构化错误不能显示为成功 |
| PI-08 工具进度与终态，部分实现 | 参考 [Pi 的事件顺序][events]。在 P1-23、P2-11 扩展[事件契约](../../contracts/tasks/__init__.py#L164-L200)、[任务 SSE](../../app/events/__init__.py) 和[页面事件处理](../../web/src/task/stream.js)。用步骤与调用标识关联开始、增量、结束、等待和恢复，区分中间说明与最终答复 | 同一租约连续运行两轮同名工具。断线、乱序、重复、取消后迟到均不能多出卡片或答复。快照与事件重建一致。工具结束时任务仍可继续，只有提交最终结果后才显示完成 |
| PI-09 运行内上下文预算，部分实现 | [当前压缩](../../app/context/__init__.py)压缩已完成问答并保留本轮调用与结果。[Pi 在工具回填后重新估算，并保留调用与结果的配对][compact]。P1-15 起每次请求前都计入工具定义、结果和输出预留，P3-11 再接分级后台摘要与过期结果拒绝 | 一次提问连续读取大文件，第二次推理前触发压缩。没有孤立工具结果，未决项、文件版本、最新更正不丢。摘要失败保留原文，仍超窗则明确阻断。页面历史不包含原始工具参数 |
| PI-10 工具与 Skill 按需加载，计划内 | P1-22、X08 已要求发布、停用和延迟发现。参考 [Pi 的 Skill 描述与正文][skills]、[MCP 的直接声明与延迟发现][mcp]。按发布版提供目录，使用时才读正文或加载定义。权限和指纹变化要反映到下一请求，并在执行前复查 | 首轮不发送待发现工具的完整定义。检索命中后下一轮能正确调用。发布后被停用或指纹变化，旧实例、重启实例和已缓存的发现结果均不能执行 |

两个实现约束会直接影响以上用例。

- [事件唯一索引](../../db/migrations/0012_reasoning.sql#L1-L3)只豁免了步骤完成、正文增量和思考增量。同一租约中第二条同类工具事件会触发唯一约束。PI-08 需要按步骤、调用和事件序号去重，保留任务终态的唯一性。
- [检查点发布](../../app/checkpoints/__init__.py#L283-L300)遇到本任务仍有操作缺回执时会阻断。PI-06 首批用同步只读工具。P5-01、P5-05 接长作业时，按[原生等待设计](../../02-Design.md#33-原生执行和持久化等待)区分已受理的作业句柄、异步结果和发送结果未知的写入。不能把未知写入当成已完成的工具结果。

## 随已有计划补验收

| 编号与计划 | 当前边界和 Pi 参考 | 建议补入原任务的验收 |
|---|---|---|
| PI-11 在途引导与排队追问，P2-06、P2-09、P3-07，X16、X17、X29 | 当前忙时拒绝新提交。参考 [Pi 的两种队列][queues]。引导在本回合结束后、下次推理前消费。明确要求“做完再问”的消息按[项目语义](../../02-Design.md#32-用户干预)在原任务结束后新建独立任务。普通新目标仍按 P3-03 处理 | 工具运行中提交“金额用万元展示”和“做完再比较去年”。前者只影响原任务后续推理，后者只创建一次新任务。压缩期间的补充不遗漏，重复投递或重启不重复消费。修改目标另走修订 |
| PI-12 定向补答、停止和恢复，P1-23、P3-04、P3-07、P5-05，X09、X29、X30 | [已有问题键](../../contracts/tasks/__init__.py#L69-L84)和任务取消。[Pi 的中止和队列控制][control]只作为交互参考。平台还要持久等待、释放槽位，区分停止生成、取消分支和停止全部 | 两个问题反序回答，跨重启只恢复对应尝试一次。工具通知不能代答。取消时保留已发送写入的核实责任。删除后迟到回复不能重建会话或唤醒模型 |
| PI-13 安全重试与耗尽提示，P2-06、P3-04、P3-09，X16、G02 | [Pi 会话层][retry]支持退避和取消重试。[当前网关](../../app/gateway/__init__.py#L61-L94)已区分未知、失权和不完整。建议将可重试性、剩余额度和允许动作展示给用户，沿用[技术重试约束](../../02-Design.md#32-用户干预) | 分别注入可证明未发送、发出后断流、明确拒绝和绑定失效。只给安全失败提供同修订新尝试。未知请求不重发、不换模型。取消等待后无新请求，恢复不重置预算 |
| PI-14 文件、附件与受限命令，P1-22、P2-05、P2-07，X07、X08、X20 | [Sandbox](../../app/sandbox/__init__.py#L324-L351)已有读、写和受限 Shell。[提交输入](../../contracts/tasks/__init__.py#L42-L49)仍是文本。参考 [Pi 的工具集][tools]、[按段读取][read]和[定点编辑][edit]。先支持受管文件列举、检索、分段读、按预期版本修改。图像输入仅在绑定模型支持时开放 | 附件固定版本后可定位某行并修改。多处命中、版本过期、越根路径不能静默覆盖。命令超时可停止，长输出按 PI-07 读取。不支持的模态在发送前提示，不能静默丢附件 |
| PI-15 按请求归集用量，P2-13，X23 | 当前有逐轮和累计用量。参考 [Pi 的用量与费用来源][cost]。按 PI-01 的请求用途区分正常生成、工具后推理、摘要和重试。区分供应商实报、目录估算和未知 | 同一任务跨租约完成并刷新。已完成请求只计一次，摘要和继续推理均入账。缺报与零分开，试跑和正式分账，报价不可用时不虚构费用 |

## 可选能力和范围边界

以下三项未见独立的 V3 交付要求，不作为 M1 的前置条件。

| 编号 | 适合加入的场景 | 最小验收 |
|---|---|---|
| PI-16 从历史节点另开 | [Pi 支持会话分支和复制][sessions]。P2-12 的回放只读。用户需要比较两种方案时，可在 P3-03 的另开机制上选择历史节点 | 新目标只带入该时点可见且仍获授权的输入。旧目标和回放不变，不继承写入资格，不重放工具 |
| PI-17 手动压缩与查看上下文 | [Pi 支持带指令压缩][compact]。当用户需要保留特定约束时，可在 P3-11 展示输入占用构成并选择摘要重点 | 压缩前后原文可查，固定编号和未决问题可追溯。取消或并发修改时不覆盖新历史 |
| PI-18 项目指令和参数化模板 | [Pi 的上下文来源][overview]与[提示词模板][templates]可供 P1-19、P2-02 参考。仅在需要跨任务复用格式时加入。项目指令须来自显式授权且版本固定的材料 | 展示生效来源及版本。模板参数不会增加工具权限，附件中的同名指令文件不会自动取得系统指令地位 |

保留[本期范围](../../04-Development-Plan.md#范围与证据)和[角色分工](../../02-Design.md#33-原生执行和持久化等待)。运行和恢复沿用原绑定，不加入运行时换模、隐式故障切换、审批、二次确认或会话分享。[Pi 扩展运行在本机进程内][trust]，本项目只借鉴调用前检查、结果处理和事件订阅，不向控制面装载用户代码。主管派工、租约接管、持久子调用和外部写入核实仍由平台负责。

## 怎样复核这份清单

在仓库根目录用 PowerShell 读取 [P1-13 的受控记录](../../tests/P1-13/controlled.jsonl#L41)。这条命令只读取已保存的样本，不请求模型。

```powershell
$records = Get-Content -Encoding utf8 tests/P1-13/controlled.jsonl | ForEach-Object { $_ | ConvertFrom-Json }
$case = $records | Where-Object { $_.case -eq 'tools' }
$case.calls[0][4]
$case.result.outcome
$case.events[-1][1]
$case.manifest.Count
```

基线依次返回 `completed`、`tool_denied`、`task.failed`、`0`。首项是网关调用结果，末项是检查点清单数。实现 PI-03 后应保留无工具专家的拒绝用例，另加授权专家的成功用例。可以对照 Pi 源码测试中的[截断调用][trunctest]、[乱序完成与引导时机][batchtest]和[整批终止条件][stoptest]设计反例。

[loop]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent-loop.ts#L172-L330
[schema]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/ai/README.md?plain=1#L541-L565
[overview]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/how-pi-works.md?plain=1#L3-L39
[prepare]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent-loop.ts#L332-L410
[preflight]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent-loop.ts#L708-L780
[queues]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/README.md?plain=1#L394-L431
[settled]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/rpc.md?plain=1#L58-L69
[finish]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent-loop.ts#L289-L329
[hooks]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/README.md?plain=1#L109-L120
[continue]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent.ts#L397-L425
[batch]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/README.md?plain=1#L109-L116
[result]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/types.ts#L431-L453
[mcp]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/mcp.md?plain=1#L218-L263
[events]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/extensions.md?plain=1#L788-L796
[compact]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/compaction.md?plain=1#L25-L136
[skills]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/skills.md?plain=1#L41-L53
[control]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/src/agent.ts#L313-L369
[retry]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/src/core/agent-session.ts#L4045-L4085
[tools]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/src/core/tools/index.ts#L95-L107
[read]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/src/core/tools/read.ts#L241-L251
[edit]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/src/core/tools/edit.ts#L18-L45
[cost]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/ai/README.md?plain=1#L237-L241
[sessions]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/sessions.md?plain=1#L36-L54
[templates]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/prompt-templates.md?plain=1#L1-L5
[trust]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/how-pi-works.md?plain=1#L41-L49
[batchtest]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/test/agent-loop.test.ts#L721-L922
[trunctest]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/test/agent-loop.test.ts#L509-L579
[stoptest]: https://github.com/earendil-works/pi/blob/v1.12.0/packages/agent/test/agent-loop.test.ts#L1855-L2022
