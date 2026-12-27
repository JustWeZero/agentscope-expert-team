# P1-22 批内顺序和长结果

在代码版本 `3ad8993`、Python 3.12 和本机已有 PostgreSQL、RustFS 镜像上运行。模型端为回环 HTTP 受控流，工具端为本机 MCP SDK 启动的真实 Streamable HTTP 服务。任务经登录后的 HTTP 接口提交。每个脚本独立建库、移除容器和卷，不读取现有服务数据。

| 命令 | 现场记录 | 核对结果 |
|---|---|---|
| `python tests/P1-22/batch/onsite.py` | [预加载](onsite.jsonl) | 默认串行峰值 1。显式指定两个独立读并发时峰值 2，完成为 B、A，模型按 A、B 消费。A 的结束标志不丢弃 B。取消后只有 A 到达服务。 |
| `python tests/P1-22/batch/onsite.py --lazy` | [按需加载](lazy.jsonl) | 目录和定义分别封存，活动中不显示其正文。真实工具按 E、L 执行，E 失败，L 成功。模型四次请求，两个目录回执和两个 MCP 调用。 |
| `python tests/P1-22/batch/results_lab.py` | [引用校验](segments.jsonl) | 对真实任务已完成的调用写入受控测试投影。更改任务、尝试、修订、版本均 404，超限 422。撤权后原引用 404，快照无旧引用。 |
| `python tests/P1-22/integration.py` 加或不加 `--lazy` | [预加载单项](single.jsonl)、[按需单项](single-lazy.jsonl) | 正式 Runner 只调用一次需要认证的远端工具。停用后调用数不增加。 |

两条 MCP 批量路径各取一次真实错误和一份 24,056 字日志。模型只收到带截断说明的片段。快照、事件和读取内容不含测试敏感值。各在同一任务引用上请求首尾 4,096 字各五次，原始耗时保存在对应记录的 `samples_ms`。关闭工具包后原引用均为 404。计时包括本机 HTTP 与鉴权，供复核，不据此推断部署性能。

`python -m pytest -q tests/P1-22/batch` 还检查同名调用跨两轮回填、错序、缺项、重复、无效并发限制、串行屏障与撤权取消。原单项实现对两项调用解包时报错，见 `test_feedback.py`。在 `c53d4be` 上，按需工具成功后明细为空。迁移 0031 为实际调用记录目标版本，读取时必须匹配任务、授权和来源。
