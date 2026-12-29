# A2A 主管定义与权限预览

## 三类候选混编

在 `19a0ce8` 的生产构建和全新 0084 库上，用普通成员新建个人主管，用空间管理员新建空间主管。两者各选第 1 版的原生、A2A 和 MCP 专家。

| 角色 | 候选编排 | 重开与自动保存 | 试跑权限 | 发布记录 |
| --- | --- | --- | --- | --- |
| 普通成员 | [个人候选](mixed/personal-selected.png) | [个人步骤](mixed/personal-step.png) | [个人预览](mixed/personal-supervisor-trial.png) | [个人发布](mixed/personal-published.png) |
| 空间管理员 | [空间候选](mixed/shared-selected.png) | [空间步骤](mixed/shared-step.png) | [空间预览](mixed/shared-supervisor-trial.png) | [空间发布](mixed/shared-published.png) |

1. 在“智能体中心”新建主管。空间管理员先进入“空间管理”。在“候选编排”逐一加入、移除再加入三类专家。检查来源和第 1 版。展开乙仓 A2A 的“能力与范围”，检查用途“按仓库查询”、技能 `stock` 和文本、图片模态。
2. 在“团队约束”添加甲乙丙三步。甲仓禁用工具，乙仓只允许 `stock`，丙仓只允许 `stock_agent`。三步均要求输入 `date`、输出 `quantity`。保存、刷新，用同一角色重开草稿。将乙仓步骤改名为“乙仓按日盘点”，检查自动保存。
3. 进入“试跑”，填写测试日期并点击“核对本次权限”。核对乙仓为 A2A 1.0 HTTP+JSON、丙仓为只读 MCP，两者都只允许外发 `date`。左栏显示尚无试跑记录。
4. 在“版本”核对“无工具预览”，再发布“固定三仓查询”。发布记录出现第 1 版。脚本读取发布内容，核对三位候选的来源、编号和第 1 版，以及三步的技能和字段。发布后对话预览同样只允许向相应外部技能或工具发送 `date`。

本次在权限预览处停止，实际派工见[三仓调用与交付](../browser.jsonl)和[草稿试跑 T](../live.jsonl)。[混编记录](mixed/run.jsonl)第 4、6 行给出各角色的固定引用和字段，第 8 行记录 8 次 A2A 卡片读取和 4 次 MCP 工具发现。A2A 和 MCP 业务调用均为 0。回环模型配置验证有 2 次请求，其后推理请求为 0。页面异常为 0。记录中的编号仅用于本次隔离库。

在工程根目录使用项目虚拟环境运行以下命令，需已安装网页依赖、Chromium 和本地 PostgreSQL 测试镜像。脚本使用临时库和回环端口。新截图写入 `tests/P4-05/.runtime/editor/mixed`。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd run build --prefix web
.venv/Scripts/python.exe -B tests/P4-05/editor_ui.py
```

## 原 A2A 单项记录

下列记录来自 `be13e6f` 的生产构建和全新 0084 库。页面先在个人连接与空间接入中心分别导入独立服务的卡片并发布技能，再建立两份主管定义。

| 管理范围 | 添加、移除、重新选择 | 刷新后改名并自动保存 | 主管发布 | Worker 试跑预览 |
| --- | --- | --- | --- | --- |
| 个人 | [个人候选](personal-selected.png) | [步骤](personal-step.png) | [版本](personal-published.png) | [权限](personal-trial.png) |
| 空间 | [空间候选](shared-selected.png) | [步骤](shared-step.png) | [版本](shared-published.png) | [权限](shared-trial.png) |

[个人主管](personal-supervisor-trial.png)和[空间主管](shared-supervisor-trial.png)均已核对真实试跑授权，确认技能和外发范围。两份主管均在“版本”页核对无工具预览，读取发布内容确认固定候选第 1 版、允许技能 `stock`、必需输入 `date` 和必需输出 `quantity`。主管的 `chat/preview` 只允许向对应技能发送 `date`。两份 Worker 均打开真实试跑权限预览，显示 A2A 1.0 HTTP+JSON。

[记录](run.jsonl)中的两次本地模型请求只用于验证测试模型配置。此后模型请求和 A2A 业务请求均为 0。本用例不启动试跑或主管委派，真实执行另见[三仓调用与交付](../browser.jsonl)和[草稿试跑 T](../live.jsonl)。
