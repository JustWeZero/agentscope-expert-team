# P3-02 逐次工具授权

2026-12-28 在 Windows 上复测 `dc1f341`，临时 PostgreSQL 迁移至 `0055_supervisor.sql`。运行使用 RustFS、真实 API 与登录、Chromium、AgentScope 和只监听回环的 HTTP 模型与 MCP 服务。预览或运行使用非管理员账号。计数器是临时数据库中挂在正式和试跑记忆表的写入触发器，另核对 MCP 对端的实际工具流水。模型会故意要求未声明的写入。

| 证据 | 实际结果 |
| --- | --- |
| [直接使用、试跑与撤权](server/limits.jsonl) | 核对页显示只读和外发字段。只读会话和真实只读试跑均未落库或创建问题，修改同一试跑的限制被拒绝。交换两种预览指纹各得 409。只读计算返回 36，授权写入一次。工具声明后停用成员，未落库。 |
| [委派和变量](server/children.jsonl) | 签发任务、委派边、独立实例，使用当前目录和 P3-01 步骤判定后冻结。只读目标、只读步骤和只允许计算均零写入，允许记忆写一次。子级不能扩大父级范围。未授权子任务零次兑换和 MCP 调用，授权子任务同一变量核对两次且实际请求一次。 |
| [提交依赖](server/children.jsonl) | `submit_after` 等待时只声明已授权的原生计算，模型要求写入时被拒绝，记忆表无新增。策略检查拒绝同名远端工具和延迟发现。上游完成后，后继按原授权写入一次。上游失败后，后继授权检查返回 `forbidden`，写入零次。 |
| [旧发现结果](server/drift.jsonl) | MCP 声明变化时仅保留本地列举和两次检查，重启复查仍拒绝。 |
| [X14-01 复测](server/regression.jsonl) | 模拟、计划过期、声明后撤权各零写入。真实试跑与直接使用各一次。参数错误与伪造用户均无写入，纠正后正常调用。正式与试跑账单分离。 |

子任务测试在临时数据库签发契约，真实主管自主派发由 P3-06 联验。Chromium 核对页显示“可写对象 无”和“可能接收方 无”。发送后页面显示“工具请求已拒绝”，未出现工具审批框。`server/limits.py` 将截图写入 `server/.runtime/`。

首次启动临时 PostgreSQL 时连接超时，重建临时环境后通过。模型请求未声明的工具时，执行器返回 `tool_denied`，部分回合在退出时还记录了 `deploy/runner/guest.py:462` 的 `ValueError`。拒绝路径按数据库计数、MCP 请求和待办记录核对。

## 同条件计时

以下为此前的 P3-02 直接调用对照，未计入本次新增的委派屏障检查。各组耗时范围重叠，不能据此判断加速或退化。

[主线 7f4d021](../e2e/p2/authority-baseline.jsonl) 与[隔离分支](server/standalone.jsonl) 分开测量时出现较大波动。改用同一用户、发布版、数据库和回环服务，两个常驻进程加载各自的代码，预热一对后交替顺序。[六对完整执行](server/paired.jsonl) 含预热共 14 笔写入，无重复。预览与提交仍有较大波动，另外关闭执行消费，仅对照请求到返回收据的耗时，详见[八对 HTTP 请求](server/requests.jsonl)。临时队列容量 20，首次尝试 12 对未消费任务遇到 429，改为 8 对。

| 中位数，毫秒 | 主线 | 候选 | 倍数 |
| --- | ---: | ---: | ---: |
| 预览 | 255.63 | 278.54 | 1.090 |
| 提交 | 370.58 | 437.92 | 1.182 |
| 执行 | 3212.34 | 3317.06 | 1.033 |

## 复测

在项目根目录运行，使用已安装的本机依赖和缓存镜像。先在 web 目录构建页面。

```powershell
python -m pytest tests/P3-01 tests/P3-02/server -q
python tests/P3-02/server/limits.py
python tests/P3-02/server/children.py
python tests/P1-22/integration.py --lazy --drift
python tests/e2e/p2/authority.py
python tests/e2e/p2/authority.py --performance
python tests/P3-02/server/paired.py
python tests/P3-02/server/paired.py --requests
```
