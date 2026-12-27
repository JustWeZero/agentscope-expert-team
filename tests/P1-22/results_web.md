# 任务结果与文件分段读取

[Chromium 记录](results_web.jsonl)和 [验收脚本](results_web.py)使用真实 API、PostgreSQL、RustFS 和受控回环。两个任务先由执行器完成同名工具调用，再由夹具在对应调用记录上写入展示用结果。因此 [文件列表与命中行](results/screenshots/files.png) 上方显示的是夹具调用名 `read_record`。浏览器场景验证结果展示、按版本读取和撤权清理。实际文件读写、命令停止与权限检查另见 [容器验收](sandbox.jsonl)。

| 操作 | 结果 |
| --- | --- |
| 展开文件查询 | 显示相对路径、版本摘要、字节数、命中行号和结构化内容。预置的口令字段未出现在页面 |
| 检查 [工具错误](results/screenshots/failure-narrow.png) | 错误行单独标明调用失败，同一任务其他正常结果保留 |
| 读取 17516 字符日志 | 首段、下一段、上一段、指定第 400 字符与 [尾段](results/screenshots/tail-narrow.png) 分别对应偏移 0、4096、0、399、13420。尾段可见脱敏标记与最后一行。连续 5 次按钮点击到片段可见的中位耗时为 240.09 毫秒 |
| 在读取期间停用工具来源 | 再读原引用返回 404。[已读片段和详情被清空](results/screenshots/revoked.png)，刷新后页面不再提供读取按钮 |

在仓库根目录执行 `npm.cmd --prefix web run build`，再运行 `python tests/P1-22/results_web.py review`。每轮换用新的目录名，截图位于 `tests/P1-22/.runtime/review`，请求号和时间写到标准输出。需要离线依赖、Playwright Chromium 及本机已备 PostgreSQL 与 RustFS 镜像。
