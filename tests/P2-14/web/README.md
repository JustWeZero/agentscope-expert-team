# G08 空间定义与成员调用

[操作记录](verified.jsonl)来自两个不同 Chromium 上下文和真实登录会话。管理员在[空间管理](editor.png)中添加预加载 Skill，确认可选资源只含空间模型，用保存记忆工具校验成员可写范围。打开试跑入口，预览职责和提示词，命名发布，再检查引用此版本的[报告主管](impact.png)。真实隔离试跑、并发更新、跨成员和 API 密钥验证见[服务端记录](../server/README.md)。

普通成员看到只读版本，无法查看提示词或 Skill 正文。通过[直接点名](mention.png)确认权限并完成一次实际任务。AgentScope 使用回环模型收到一次带指定 Skill 的请求。管理员读取该任务返回 404。停用共享专家后，默认主管失效，成员重新打开页面时须重新选择目标。

```powershell
$env:PYTHONPATH=$PWD.Path
$env:PYTHONUTF8='1'
$env:AET_WEB_DIST=Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe tests/P2-14/web/management.py ([guid]::NewGuid().ToString('N'))
```
