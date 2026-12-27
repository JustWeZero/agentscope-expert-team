# M2 普通成员联验

[member.py](member.py) 在独立 PostgreSQL、RustFS、生产构建与 Chromium 中运行。模型使用本机可计数的 HTTP 测试服务，调用由 AgentScope 执行。文件列表读取本次任务的私有存储，测试适配器限定为列表操作，未启动独立 Sandbox。容器和文件写入另见 [P2-07](../../P2-07/server/README.md)。

1. 普通成员在个人空间导入离线 Skill，创建原生专家，保存五项工具和 Skill。在[真实试跑](trial.png)中写入独立记忆，检查没有正式会话。
2. 发布第 1 版，点名并附加核对.txt。[正式提交](review.png)可写本人的专家记忆。模型请求中出现 Skill 指令。依次核对写入、召回、历史、收件箱与文件列表。召回只有正式内容。
3. 重新打开核对一份答复、五项工具事件和原附件。删除会话后，原有六个入口不可读，成果及近期列表均为空。
4. [计数记录](member.jsonl)中试跑 2 次、正式 6 次，网关请求号去重后共 8 个，与模型端一致。另见[空间双成员](../../P2-10/README.md)、[在途引导及压缩](../../P2-13/server/integrated.jsonl)和[排队追问](../../P2-09/server/README.md)。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe -B tests/e2e/p2/member.py ([guid]::NewGuid().ToString('N'))
```

## 权限与文件并发

[授权联验](authority.py)在真实试跑和正式请求前读取范围。修复前已过期的试跑可留下 [1 个问题](authority-before.jsonl)。[修复后](authority.jsonl)模拟与过期计划均无写入，已授权真实试跑写入一次。正式调用两次错误参数都遭拒绝，修正后写入一次。声明后撤权，下游调用为零。正式发送前可核对外发字段与所选附件。

[文件联验](delegated.jsonl)通过 [agents.py](../../P2-07/server/agents.py) 运行两份已发布的专家定义。测试构造任务关系，使用正式委派权限接口保存第二位专家的独立指令。两进程都读取已授权文件，第二位的初始上下文不包含根消息和原附件正文。两个写入产生一个新版本和一个冲突，原文件不变。两份长结果均能定位尾段。该项覆盖子任务输入隔离，主管自主派工另在 P3 测试。

```powershell
.venv/Scripts/python.exe -B tests/e2e/p2/authority.py
.venv/Scripts/python.exe -B tests/P2-07/server/agents.py
```
