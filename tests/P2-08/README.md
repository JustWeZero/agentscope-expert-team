# X19 成果与来源

任务完成事件固定成果标识、生产者、修订、尝试和来源文件版本。试跑不进入清单。每次请求清单、正文或下载均重新检查当前授权。模型声称已验证也保留“未核实”标签。

[回环记录](verified.jsonl)使用正式任务、AgentScope、受控 HTTP 模型、临时 PostgreSQL、RustFS 和 Chromium。输入文件为一张图片和一份文本。首次引入此入口，主线无可比基线。

| 成果 | 详情内联 | 三次打开至数据与来源可见的中位数 |
|---|---|---|
| [条形图](bar.png)，4,096 字节 | 是 | 414.26 ms |
| [表格](table.png)，4,097 字节 | 否 | 875.57 ms |

同一内容每次导出与原文逐字相同。未知版本返回 404。停用模型后两条清单均为空，四次正文和下载请求均返回 404。浏览与撤权后新增推理为零。结构缺项、错误、伪造校验、未知版本回退用 [单项测试](test_render.py) 验证。超窗工具日志的尾段读取和撤权见 [X20 双代理实测](../P2-07/server/README.md)。

```powershell
$env:PYTHONUTF8='1'
$env:PYTHONPATH=$PWD.Path
$env:AET_WEB_DIST=Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe -m pytest -q tests/P2-08/test_render.py
.venv/Scripts/python.exe tests/P2-08/onsite.py ([guid]::NewGuid().ToString('N'))
```
