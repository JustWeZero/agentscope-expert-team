# M3 双仓联验

在工程根目录设置 `$env:PYTHONPATH="$PWD"`。测试创建隔离 PostgreSQL、RustFS 和临时用户，经实际 HTTP 发布和提交。每张票由全新进程连接执行库并启动仅有回环网络的 AgentScope Sandbox。等待期间没有活动租约。进程间用标准输入传递测试票据和临时库连接，不传开发密钥。

- 运行 `.venv/Scripts/python.exe -B -X utf8 tests/e2e/p3/warehouses.py`。用受控 HTTP 模型固定响应时序。[记录](controlled.jsonl)显示同一发布版的两份实例同时领取。乙完成、甲待答时另一目标结束。原键重投返回相同应答，新键重复答复遭拒。等待时终止实际读取问题的 Uvicorn 服务进程，新服务读到同一问题并接收答复。新执行进程只接续甲的原尝试，乙仅推理一次，主管答复一次。
- 运行 `pwsh -NoProfile -File deploy/dev/start.ps1 -VerifyTeam` 使用本机离线 Qwen3.5-9B。需准备开发脚本所要求的镜像、离线权重和 GPU。测试独立注册临时模型连接，实际主管和两仓专家均调用该连接。单模型并发上限为 1，任务和容器并行，推理请求可能排队。

[首轮真实同日联验](first-live.jsonl)验证了派工、等待、独立目标、重启和唯一答复，数量及差值正确。结论省略盘点日期。后续实机复测增加日期和来源断言。
