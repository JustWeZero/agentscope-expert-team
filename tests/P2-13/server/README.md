# X23 / PI-15 用量分账与对账

在项目 Python 环境中运行。用本机缓存的 PostgreSQL、RustFS 镜像与受控回环模型，脚本各自创建账号、库和私有对象桶，结束后回收。本分支迁移名为 `0049_usage.sql`，与任务图整合时顺延至 `0050_usage.sql`。

```powershell
$env:PYTHONUTF8 = '1'
$env:OPENBLAS_NUM_THREADS = '1'
python tests/P2-13/server/charges.py
python tests/P2-13/server/takeover.py
python tests/P2-13/server/guides.py
python tests/P2-13/server/performance.py
python tests/P2-13/server/paired.py
```

## 记账口径

`model_call` 的主键是网关请求号。供应商请求号可缺失或重复，只用于核对。网关与模型的核验流量没有任务账本。一次发送意图在查明失败发生于传输前时不计调用。结果未知的请求保留，忽略租约代次差异，按实际尝试和目标修订归集。删除任务时沿用原账本的级联删除。

输入包含命中缓存的词元，输出包含推理词元。仅把输入和输出相加。Chat 读取 `prompt_tokens_details.cached_tokens` 与 `completion_tokens_details.reasoning_tokens`，Responses 读取 `input_tokens_details.cached_tokens` 与 `output_tokens_details.reasoning_tokens`。供应商显式报告 `usage.estimated=true` 时归入估算，其他有效报告归入实报。无数据时保留未知。只要有一笔缺项，就不把已知小计冒充该项总计。已结束请求按起止时间区间的并集计时。

成员在当前工作空间读取 `GET /api/v1/usage`。可选 `account=formal|trial`、`root_id` 和 `offset`。同一根下列出全部目标修订、执行和尝试。每页 25 行，总计覆盖当前筛选范围。仅空间管理员可用 `GET /api/v1/usage/shared` 读取本空间供应的模型版本汇总。再按 `asset_id`、`version`、`account` 调用 `GET /api/v1/usage/shared/requests`，可用 `provider` 精确过滤供应商请求号。结果只包含调用人编号、请求号、用量与时段等信息。身份来自服务端会话或个人 API 密钥。

## 实验

- [同一成员的正式任务与试跑](charges.jsonl)使用已验证的空间模型。正式三次包括实测零、缺报与重试后的实报。预发送超时未触达模型，下一尝试只新增一笔 19 词元。试跑另计一笔估算 15 词元。并行区间相加 10 秒，合并后 8 秒。另验证非法分项、旧端不报分项、已封存数据不可改、成员不能直读账本、账号与空间不匹配时拒绝。
- [跨租约接管](takeover.jsonl)使用个人发布模型、真实 MCP 只读查询和 AgentScope 子进程。先完成一轮历史。下一任务在结果提交后中断驱动，两个进程竞争接管。回环分词端在历史与工具结果同时出现时报告窗口压力，触发摘要。网关三笔依次 24、20、19 词元，合计 63，含缓存 7、推理 3。核对每笔上下游请求号、答复引用与工具实读次数。刷新、提交收据重放和事件回放各两次都没有新增请求。
- [迟到引导与追问](guides.jsonl)复用 P2-09 完整接管及压缩期间补充要求用例。四个根任务共八笔，工具后推理两笔、迟到引导续答一笔、摘要一笔。模型未报用量，全部保留未知。

## 性能

单并发、同一控制模型、单个已完成任务。客户端从发起 GET 到收到可读 JSON。主线无独立用量页，保留首次查询样本，并比较已有任务快照。

| 组别 | 快照中位数 | 本人用量 | 空间汇总 |
| --- | ---: | ---: | ---: |
| [cf7000d 改动前](baseline.jsonl) | 443.58 ms | 无基线 | 无基线 |
| [首轮候选](contended.jsonl) | 772.74 ms | 238.00 ms | 257.55 ms |
| [最终分库样本](performance.jsonl) | 688.39 ms | 159.93 ms | 166.61 ms |

以上每项各五次。`performance.py --baseline` 只采快照。分库样本的快照超过建议比例，其中最终五次从 819.29 ms 降至 475.20 ms。为控制时段与数据库差异，[同库交替比较](paired.jsonl)使用 `git archive` 提取 cf7000d 旧 API，在同一临时库同一账号同一任务上运行两个本机 API，各预热一次。十组轮换先后顺序，旧版中位 502.725 ms，候选 400.405 ms，比例 0.796。此组只比较读取路径，两版共用候选库结构。全部测试中新版读取重复入账为零。浏览器交互另见 [Web 验证](../web/README.md)。
