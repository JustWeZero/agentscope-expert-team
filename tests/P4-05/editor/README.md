# A2A 主管定义与权限预览

[Chromium 脚本](../editor_ui.py)在 `be13e6f` 的生产构建和全新 0084 库上通过。页面先在个人连接与空间接入中心分别导入独立服务的卡片并发布技能，再建立两份主管定义。

| 管理范围 | 添加、移除、重新选择 | 刷新后改名并自动保存 | 主管发布 | Worker 试跑预览 |
| --- | --- | --- | --- | --- |
| 个人 | [个人候选](personal-selected.png) | [步骤](personal-step.png) | [版本](personal-published.png) | [权限](personal-trial.png) |
| 空间 | [空间候选](shared-selected.png) | [步骤](shared-step.png) | [版本](shared-published.png) | [权限](shared-trial.png) |

[个人主管](personal-supervisor-trial.png)和[空间主管](shared-supervisor-trial.png)均已核对真实试跑授权，确认技能和外发范围。两份主管均在“版本”页核对无工具预览，读取发布内容确认固定候选第 1 版、允许技能 `stock`、必需输入 `date` 和必需输出 `quantity`。主管的 `chat/preview` 只允许向对应技能发送 `date`。两份 Worker 均打开真实试跑权限预览，显示 A2A 1.0 HTTP+JSON。

[记录](run.jsonl)中的两次本地模型请求只用于验证测试模型配置。此后模型请求和 A2A 业务请求均为 0。本用例不启动试跑或主管委派，真实执行另见[三仓调用与交付](../browser.jsonl)和[草稿试跑 T](../live.jsonl)。

在工程根目录运行以下命令。截图写入 `tests/P4-05/.runtime/editor`。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
npm.cmd run build --prefix web
.venv/Scripts/python.exe tests/P4-05/editor_ui.py
```
