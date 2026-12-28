# MCP 外部专家操作手册

适用于 P4 的单项工具。发布连接只允许成员按授权向外调用，连接本身不能被点名，也不会开启入站访问。远端作业只按服务声明提供原号核实、读取和停止入口。当前没有后台轮询、回调或作业恢复。

## 登记与发布

1. 部署方先按[凭据和网络设置](../../ops/credentials/README.md)核对目标库和部署密钥。内网 HTTPS 在 `AET_MCP_TARGETS` 登记完整端点、允许网段、叶证书摘要和所需私有 CA。所有 DNS 地址均须合规，禁止重定向。完全离线现场保持 `offline`，不要为排障放开出口。本机 HTTP 测试端点要逐项列入 `AET_MCP_ENDPOINTS`。服务需在认证后持续返回同一 `MCP-Subject`。
2. 空间管理员在“智能体接入中心”新建连接。个人连接由本人在“个人连接”登记。凭据只在受保护的输入框或运维命令的无回显提示中输入。保存后执行“只读检测”，核对协议、主体、端点和工具差异。检测只能读取服务信息与清单。另点“只读试跑”会实际调用所选查询工具。
3. 选择单项工具，核对参数结构、结果类型与最少外发字段。对写入工具逐一绑定服务实际支持的查询、读取、停止动作。系统生成 `operation_id`，不要让成员手填。保存能力配置，重新检测后发布连接。名称或描述里出现“agent”“作业”等词不会增加权限。
4. 在定义中心选择已发布的连接版本与一项能力，发布外部专家。普通成员可在个人定义中选择获准的空间连接，或直接使用管理员已发布的空间专家。空间主管使用共享模型和获准的空间专家。只授权必要的目标和动作。换账号或空间后重新核对成员权限。
5. 更新前查看空间版本的“影响预览”。已有绑定继续指向原版。恢复旧版得到草稿，复制连接要另设凭据，变更后重新检测、发布和绑定。存在历史或引用时删除可能返回 409。停用会阻止新业务调用，已打开的旧预览也要重新核对。凭据轮换前先核实未决写入。轮换失败应核查旧版是否可用，成功后原记录仍固定旧版。

## 使用前核对

在草稿试跑、直接点名或主管派工前，检查本次模式、接收方和端点、专家与连接版本、可写工具、外发字段、文件版本及原号核实能力。若发现其他目标的参数、未选文件或无关会话材料，返回修改。预览、模拟、只读拒绝和过期授权都不能写入。真实试跑会按已授权范围实际写入，请用隔离服务和合成数据。

缺少参数时只向原任务的定向问题补答，核对目标、修订和来源。旧修订被拒后刷新原任务，勿换号重发。双仓中乙仓中断时保留甲仓已完成的成果。核对各仓目标、日期、引用与回执，主管只应使用当前有效的结果。

## 结果未知时

**请勿重复提交。** 打开原任务或原试跑中的“核实详情”，逐笔核对操作号、服务主体、工具、版本与字段来源。

| 现象 | 处置 |
|---|---|
| 仅有发送标记 | 标记时间不能证明请求已经发出。保留未知状态，按页面所示责任方核查。 |
| 已受理、断流或查询查无记录 | 有查询能力且仍在跟踪时，打开详情会按原号查询一次。需要时点“刷新核实进度”。连续 404、错号或断流都不能证明写入失败。把详情中的原数字操作号交给原服务经办人核对。 |
| 服务仅支持提交 | 使用前即会提示无法按原号查询。由任务发起人联系原服务核实，不会生成虚假的转交标识。 |
| 无法验证原身份、凭据或工具 | 检查原端点、证书、主体和凭据版本。停用发布后仍可按原只读授权核实。旧凭据失效时联系原服务，不要改用其他身份或新凭据替代。 |
| 已受理且允许远端停止 | 明确需要停止时点“请求远端停止”并确认。每笔最多发一次，发送后仍需核实远端结果。未知状态不允许停止远端。 |
| 想结束本地等待 | 选“停止跟踪”并确认。保留原核实信息，停止自动查询，远端操作不会因此撤销。 |
| 已确认成功 | 仅在声明读取能力且当前仍有权限时点“读取结果”。检查原号与结果引用。 |

## 删除后由运维核实

删除前查看未决笔数，复制页面提供的核实标识并按受限运维记录保管。提示中的笔数是当时的快照，删除时新增的未决写入也会保留最少核实字段。删除不会撤销远端写入，旧会话和成果链接应失效。请勿为查单重建会话。

在受信环境中分别为 `DATABASE_URL`、`TASK_DATABASE_URL`、`VERIFIER_DATABASE_URL` 配置同一库的 `aet_identity`、`aet_tasks`、`aet_verifier` 非特权角色，同时保留原服务网络策略和部署密钥。无需扩大任务角色权限。先单独核对库标识。

```powershell
python -m app.connectors.operations
```

将显示的 `主机:端口/库名/库编号` 与运维台账独立核对。将台账中的预期值放入 `$ExpectedDatabase`。每次只处理一笔，`$Reference` 可用删除时复制的带连字符 UUID，或详情中的原数字操作号。

```powershell
python -m app.connectors.operations $Reference --database $ExpectedDatabase
```

只有核实角色可用 UUID 在删除后核实表中匹配原号。不存在或不能唯一匹配时不访问对端。对端只会收到原数字操作号。命令退出 0 表示已收到匹配的最终回执并清除该笔核实记录。退出 1 时检查是否没有可查记录、已核销或仍未收到最终回执。退出 2 时检查标识、目标库、角色、原主体、凭据和回执。迟到结果只用于核销，不会恢复任务、交付成果或唤醒模型。

## 隔离复验

工程根目录需已有项目 Python 环境、前端依赖、Playwright Chromium、Docker 和 [M3 所需镜像](../../tests/e2e/p3/README.md)。脚本使用隔离数据库、临时账号、存储及[独立乙仓进程](../../tests/e2e/external/warehouse.py)。先运行以下无需真实模型的检查。浏览器复验会在测试目录更新同名截图。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd --offline --prefix web run build
.venv/Scripts/python.exe -B -m pytest -q tests/e2e/external/test_warehouse.py
.venv/Scripts/python.exe -B tests/e2e/external/approvals.py
.venv/Scripts/python.exe -B tests/e2e/external/interruptions.py
.venv/Scripts/python.exe -B tests/P4-04/check.py
.venv/Scripts/python.exe -B tests/P4-04/actions.py
```

- [X14-01 预授权记录](../../tests/e2e/external/approvals.jsonl)对应[模拟](../../tests/e2e/external/approval-simulate.png)、[真实试跑](../../tests/e2e/external/approval-live.png)与[直用](../../tests/e2e/external/approval-direct.png)。普通成员执行后两次授权，各提交一次，只含数量和各自操作号。拒绝和撤权后新增写入均为 0。执行计时为单次现场值。
- [G02-01 三组账本](../../tests/e2e/external/interruptions.jsonl)按发送前终止、入账后断流、连续三次原号 404 排列，分别入账 0、1、0 次。重启 API 进程后对比[查无记录](../../tests/e2e/external/missing-before.png)和[停止跟踪](../../tests/e2e/external/missing-stopped.png)，均为未知，无重交。
- [删除核实记录](../../tests/e2e/external/deleted.jsonl)验证错库、错角色、错标识均零请求，UUID 核销后原任务仍为 404。另见[原号读停与轮换记录](../../tests/P4-04/README.md)。

主管联验另需按[首次运行](first-run.md)准备项目指定的 DeepSeek 官方 API。只在获准使用该模型的开发环境运行，禁止输出配置或把密钥写到命令行。保持上面的环境设置，执行以下脚本。

```powershell
.venv/Scripts/python.exe -B tests/e2e/external/mixed.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_jobs.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_ui.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_denials.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_package.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_questions.py
.venv/Scripts/python.exe -B tests/e2e/external/mixed_timing.py
```

用 M3 双仓作为对照，保留甲仓原生专家，将乙仓分别换成只读 `stock_agent` 和声明 `transfer`、`status`、`read`、`stop` 的独立服务。对照同目录各脚本同名的 JSONL 记录，按根任务、子任务、操作号和结果引用关联任务图、对端请求和回执。只读查询只发送日期，写入只发送数量与平台操作号，关联动作只发送原号。分别统计直用、试跑、委派的调度等待和服务调用。一个逻辑写入多次提交、越权外发、未知后重交或未授权动作均应判为失败。
