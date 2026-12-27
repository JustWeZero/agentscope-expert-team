# P2-09 服务端验证

在项目根目录使用项目虚拟环境。本地 Docker 须预先缓存 PostgreSQL 与 RustFS 测试镜像。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
.venv/Scripts/python.exe tests/P2-09/server/messages.py
.venv/Scripts/python.exe tests/P2-09/server/delivery.py
```

`messages.py` 通过真实库和受限身份检查逆序回复、重复投递、读回、过期尝试及跨账号拒绝。`delivery.py` 运行正式调度器、AgentScope 2.0.13、对象存储和本机 HTTP 模型夹具。夹具模拟上下文压力，并在持久候选与水位提交后停止当前驱动，由下一租约接管。

迟到引导在同一任务内按原绑定和预算完成文本收尾。已完成的工具调用不会重放。压缩期间到达的引导仅进入后续推理，排队追问只生成一个新根。另验证了工具撤权后停止交付、被动投递转跟进的合批、已读后转跟进不唤醒，以及成果撤权后旧引用不可读。

脱敏运行结果见 [evidence.jsonl](evidence.jsonl)。
