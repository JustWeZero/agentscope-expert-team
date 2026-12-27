# P2-06 服务端验证

在项目根目录使用已安装项目依赖的 Python。Docker 须已缓存测试使用的 PostgreSQL 15.20 与 RustFS 镜像。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
.venv/Scripts/python.exe tests/P2-06/server/controls.py
.venv/Scripts/python.exe tests/P2-06/server/lifecycle.py
```

`controls.py` 使用独立数据库和正式 API 权限，覆盖实例隔离、取消及重用、修订代次、收据查重与重读。`lifecycle.py` 再启动独立对象存储，使用正式调度、网关和 AgentScope 2.0.13 驱动，模型服务是本机 HTTP 测试对端，执行前连接超时由夹具注入。两份夹具退出时会清理自己的容器和卷。

生命周期核对实际模型请求和持久账本。原根恰有两次请求，引导只进第二次，排队追问只产生一个同实例新根。并行排队的第二实例在修订后仍使用其原始附件版本。发布 v2 后，未发送的 v1 尝试可以安全重试，断流、明确拒绝、预算耗尽、实例已被复用、取消及撤权分别验证拒绝路径。关闭旧绑定后，用户另开 v2 才会发到第二个模型。

脱敏运行结果见 [evidence.jsonl](evidence.jsonl)。
