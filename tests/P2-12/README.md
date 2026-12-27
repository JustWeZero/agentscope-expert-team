# P2-12 历史回放验证

在项目根目录使用已安装项目依赖的虚拟环境。Docker 须已缓存测试所用的 PostgreSQL 和 RustFS 镜像。浏览器现场使用项目的本机 Chromium。

```powershell
npm --prefix web run build
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
.venv/Scripts/python.exe tests/P2-12/onsite.py --web
```

省略 `--web` 可只重跑 HTTP 与数据库断言。夹具使用环回模型和独立存储，退出时清理所属容器和卷。

在任务开始前打开回放，再修改文件版本、追加候选并完成任务。旧回放的高水位、时间点和文件第一版不变。重开后可以拖到新上界并读取已产生的成果，仍可回到早期时点；该时点没有新文件、候选或最终答复。测试还逐页核对固定前缀、缺失历史提示、另一账号打开相同地址和撤权后打开的页面。回放页面的 API 请求均为 GET，模型与工具账本没有额外调用。

[verified.jsonl](verified.jsonl) 保存同一任务对照数据。普通事件页与固定历史事件页各交替请求五次，单页上限相同。
