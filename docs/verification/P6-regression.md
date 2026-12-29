# P6 候选回归索引

本表按 [验收清单](../../03-Parity.md) 编排。脚本路径相对 `tests/`，除非另有说明。用 [阶段记录](P6.md) 区分本机、受控和现场。表中每行给出复核入口和检查点。实跑状态以该次原始记录为准，索引覆盖数不计作通过数。

| 编号 | 复核入口 | 检查点与边界 |
|---|---|---|
| X01 | P1-16/auth.py、P6-04/onboarding/scenario.py | 首设、邀请和重复兑换 |
| X02 | P1-16/spaces.py、P1-17/access.py | 公共空间、个人空间、默认落点 |
| X03 | P1-17/isolation.py、P1-17/access.py | 成员和非成员可见性 |
| X04 | P1-18/cross_revocation.py、P6-01/access.py | 密钥撤回、错误身份 |
| X05 | P1-19/permissions.py、P6-02/onsite.py | 公共空间和操作员权限 |
| X06 | P1-20/releases_api.py、P1-20/test_network.py | 发布、停用、端点限制 |
| X07 | P1-21/isolation.py、P1-21/variables.py | 变量和执行隔离 |
| X08 | P1-22/protocol.py、P1-22/integration.py | 正常调用、目录变化、延迟载入 |
| X09 | P1-23/server/recovery.py、P6-01/onsite.py | 恢复游标、撤权、删除 |
| X10 | P6-02/onsite.py、P3-05/scheduling.py | 阻断池、调度与恢复 |
| G06 | P1-15/c/onsite_c.py、system/offline/continuation/run.py | 已提交步骤、接管、故障矩阵 |
| G07 | P1-25/onsite.py | 空间模型和个人模型的边界 |
| X11 | P2-01/options.py、P2-01/api/drafts.py | 可选资源、定义和目录 |
| X12 | P2-02/releases.py | 草稿修订和版本冻结 |
| X13 | P2-03/backend/distribution.py、P6-04/onboarding/scenario.py | 预置、接收与授权 |
| X14 | P2-04/server/trials.py、system/release/inflight/run.py | 试跑隔离、真实调度路径 |
| X15 | P2-05/images/bindings.py、e2e/p2/member.py | 对话入口、图像和权限 |
| X16 | P2-06/server/lifecycle.py、P2-06/server/controls.py | 实例、重试、撤销 |
| X17 | P2-09/server/messages.py、P2-09/server/delivery.py | 定向回复、订阅、完成通知、迟到引导 |
| X18 | P2-08/test_render.py、P6-01/onsite.py | 图节点、关系和子任务 |
| X19 | P6-01/onsite.py、system/release/documents/run.py | 部分交付和来源读取 |
| X20 | P2-07/server/versions.py、system/release/documents/run.py | 受管文件、冲突和固定版本 |
| X21 | P2-10/roles.py | 实例记忆和作用域 |
| X22 | P2-12/onsite.py、P2-11/server/branches.py | 历史、分支和访问控制 |
| X23 | P2-13/server/charges.py、P6-03/checks.py | 实际用量、试跑分账，无多币种 |
| G08 | P2-14/server/scopes.py、P2-14/server/lifecycle.py、P2-14/web/management.py | 空间发布和成员使用 |
| X24 | P3-06/modes.py、P3-05/barriers.py | 模式和依赖界限 |
| X25 | P3-02/server/children.py、P3-02/server/limits.py | 批量派发与限制 |
| X26 | P3-03/server/revisions.py | 目标修订与旧版本隔离 |
| X27 | P3-08/flow.py、system/release/documents/run.py | 双仓日期及非仓库文档修订 |
| X28 | P3-10/inherit/reopen.py、transitive.py、verify_pending.py | 另开、跨版本及待核实项 |
| X29 | P3-07/browser07.py、scope07.py、controls07.py | 待办、反序补答及失效 |
| X30 | P3-04/server/budget.py、P5/processes.py | 预算、挂起和恢复 |
| X31 | ../docs/verification/p4/writes.py | 预授权与被拒绝的写操作 |
| X32 | P3-11/onsite.py、P3-11/test_budget.py | 搜索、隔离、上下文 |
| G01 | P3-01/onsite.py、P3-01/test_supervisor.py | 主管和团队候选 |
| G02 | P6-01/faults.py、P3-09/operations/api.py | 用执行角色重放旧故障，不给调度角色额外授权 |
| X33 | P4-02/test_catalog.py、P4-05/access.py | 专家目录和连接权限 |
| X34 | P4-01/test_security.py、system/release/inflight/run.py | 私有 CA、过期证书、凭据轮换 |
| X38 | P4-05/wire/test_outbound.py、P4-05/continuation.py、P4-05/directed.py | 仅 A2A 出站 |
| X40 | P4-07/test_actions.py、P6-01/faults.py | 核实渠道和未知操作 |
| G03 | P4-03/test_capability.py、P5/processes.py | MCP 能力及受控服务 |
| G05 | P4-03/test_capability.py、P4-01/test_security.py | 能力约束和禁用动作 |
| G09 | P4-10/test_publication.py、P4-05/access.py | 空间接入发布与授权 |
| X41 | P5-01/jobs.py、P5-01/test_job_contract.py | 原号提交、远程入账 |
| X42 | P5-02/fairness.py、system/release/inflight/run.py | 公平性、限流和恢复 |
| X43 | P5/test_callback_results.py、P5/processes.py | 签名、乱序与回放 |
| X44 | P6-01/retrieval.py、P5/test_callback_results.py | 重新验证、缓存和分页 |
| X45 | P5-05/test_wait_resume.py、P5/processes.py | 等待超过 24 小时、作业到期 |
| X46 | P5-06/test_subcalls.py、P5-06/test_child_access.py | 子调用持久化和权限 |
| X47 | P5/test_job_controls.py、P5/processes.py | 远程取消与本地停止 |
| X48 | P5/adoption.py、P5-08/interruption.py | 发送前后中断与接管 |
| X49 | P6-01/browser.py、onsite.py、access.py | 离线 HTML、代理和三客户端，负责人交互验收通过 |
| X50 | P6-03/legacy.py、checks.py、compose.py、perf.py | 历史兼容、重跑、回退 |
| X51 | P6-04/check.sh、imports.py、system/offline/field.sh | 本机与仿真，双架构现场未验 |
| X52 | system/release/inflight/run.py、P6-02/onsite.py | 本机 Compose，目标机未验 |

## 十二个组合场景

| 场景 | 子用例 | 实际验证入口与差异 |
|---|---|---|
| 01 | G02-01 | P6-01/faults.py，标记后中断、入账后断流及查询 404，未知写入不重发 |
| 02 | G02-02 | P6-01/faults.py 的 erase_race，配合 P3-09/operations/api.py 检查删除及迟到回执 |
| 03 | X28-01 | P3-10/inherit/ 三个脚本，另开、同键冲突、转引和只查原操作 |
| 04 | X44-01 | P6-01/retrieval.py 及在途作业凭据轮换，旧绑定不可写入 |
| 05 | X27-01 | P3-08/flow.py 及 documents/final.jsonl，四种文档情形分别 8、11、9、9 次生成 |
| 06 | X38-01 | P4-05/directed.py，乙已成功只续甲，重复答复 409。入站暂缓 |
| 07 | X51-01 | live.log 与 onboarding/exercise.log，真实本机 Qwen 和受控模型分列，两种麒麟的现场模型未验 |
| 08 | X14-01 | P2-04/server/trials.py、../docs/verification/p4/writes.py，按授权前后核对写入次数 |
| 09 | X16-01 | P2-06/server/controls.py、lifecycle.py 和 web/failures.py，原失败页及另开入口 |
| 10 | X20-01 | P2-07/server/versions.py，冲突、补交和版本可见性 |
| 11 | X29-01 | P3-07/browser07.py、controls07.py、scope07.py，反序补答及撤权 |
| 12 | X45-01 | P5/processes.py --expire，隔离数据库推进等待时钟，复测迟到回执 |

X35、X36、X37、X39 和 G04 不在本次有效清单内。未恢复通用 HTTP、A2A 入站或其他暂缓能力。
