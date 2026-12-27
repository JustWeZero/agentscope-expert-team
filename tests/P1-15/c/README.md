# P1-15c 销毁与接管

2026-12-28，Windows 11、Python 3.12.10、AgentScope 2.0.13、Docker Desktop AMD64。实验从本机离线镜像启动断网 Sandbox、临时 PostgreSQL 和独立 RustFS，使用随机凭证与合成数据。没有调用外部模型。证据只含测试标识、源码摘要、计数和时序。

## 三步与同任务续答

[现场脚本](onsite_c.py)用任务 API 和独立执行角色运行。第一代在真实 Guest 写入并读回 256 字节随机文件。测试夹具只在第一步把读回的文件交给正式检查点接口。执行器继续保存工具结果与文件。旧驱动在提交后、回填前直接以 71 退出，主进程等到旧容器消失和数据库租约到期，再让两个独立池进程同步争抢。胜者在新容器逐字节读回原文件，原任务和尝试不变。每一份清单引用同一文件版本。

[受控模型](controlled.jsonl)使用回环 Chat Completions 和合成 SSE。[本机 Qwen3.5-9B](live.jsonl)经同一网关使用真实推理。窗口均为 2,048 Token。每个目标任务实际只查询一次，只有一个最终答复，均含原随机八位编号。脚本核对原 `reply_id`、原调用 ID、回执和最终请求引用，检查步骤连续、预算已用数等于已提交步数。模型对端计数含 B 的历史准备轮，受控五次 A 加一次 B 共 14 次，Qwen 一次 A 加一次 B 共 6 次，均等于账本行数。

| 场景 | 第一代已提交 | 第二代提交 | 目标任务模型请求 |
|---|---|---|---|
| A | 1 首次推理，2 查询 | 3 读取结果续答 | initial、continuation |
| B | 1 首次推理，2 查询 | 3 摘要，4 续答 | initial、summary、continuation |

## 其他中断点和反例

| 证据 | 断点或错误 | 观察结果 |
|---|---|---|
| [接管](resume.jsonl) | pending，第一步待办已封存 | 新持有者首次执行查询，第二、三步各一次 |
| [接管](resume.jsonl) | intent，第三步已登记，尚未登记模型请求 | 沿用已计入预算的步骤意图，累计使用 3 步，模型请求共 2 次 |
| [接管](resume.jsonl) | summary，第三步摘要已提交 | 仅提交第四步，摘要只请求一次 |
| [上传](faults.jsonl) | during，第二步状态对象 PUT 已返回，清单尚未上传 | 停在第一步，tool_unknown，原查询只执行一次。到期清理 2 个占用和 1 个孤立对象 |
| [上传](faults.jsonl) | uncommitted，第二步清单已上传且读回，未进入提交事务 | 同样保留第一步。到期清理 2 个占用和 2 个孤立对象，全部已提交键仍可见 |
| [模型](faults.jsonl) | completed，模型完成但未保存正文。sending，已收到响应头，尚未结账 | 各保留原账 1 笔，model_unknown，0 次查询、0 次重发、无答复 |
| [完整性](integrity.jsonl)、[断服](resume.jsonl) | 缺少已提交对象、同长度字节损坏、停掉该轮 RustFS | storage_unavailable。保留第二步，未回填、未续答 |
| [权限](integrity.jsonl) | 第二步后撤销工具 | tool_denied，未回填、未续答 |

上传实验用单次 PUT，按整批上传中的对象边界中断。只将本次临时库的上传占用提前到期。清理前、未到期、回收后和再次回收各核对一次。对端查询和模型均未因缺少已提交结果而重发。

[单项结果](unit.jsonl)包含 30 个恢复用例和 34 个 P1-15b 模型与 Guest 回归。恢复用例用真实临时 PostgreSQL、内存对象与本地 AgentScope。覆盖带旧待办升级、过期租约、旧头、清单归属与版本、尝试、修订、子路径、旧回合同号结果、输入及来源、额度和水位、同值与冲突重放。外部写入只用受控适配器，沿用原操作号核实，未接入业务系统。

## 性能

[原版 d6bb697](baseline.jsonl)和[候选版](controlled.jsonl)各重复 5 次 A。两组都用 15 秒租约、单任务、两槽竞争、相同文件大小和字段，只有一次有效接管。先跑基线再跑候选，机器负载可能不同，不能据此推断领取提速。时间单位为毫秒，括号内为最小和最大样本。

| 指标 | 原版 | 候选 |
|---|---|---|
| 请求至领取确认 | 303.96（293.41 至 335.59） | 224.90（214.75 至 267.49） |
| 领取至第三步提交 | 5 次 model_unknown，无可比值 | 3412.41（3280.18 至 5200.95） |
| 新容器启动 | 3030.30（2441.15 至 3359.18） | 2514.39（2439.98 至 3360.53） |
| 每轮读取与写入字节 | 0、0 | 10899、3565 |
| 重发已完成调用、步骤跳号 | 0、0，未恢复 | 0、0，均完成 |

`claim_ms` 用进程时钟，从放行后的申请算到池确认领取与启动，不含尚未到期的租约等待。候选版 5 次均一次扫描领取。`claim_to_step_ms` 用数据库同一新代的 `task.claimed` 至首个 `step.completed` 的时间差。新容器启动占主要时间。字节数按新代 Store 实际成功读写的正文累加，包括清单、重复校验与封存。受控 B 单样本 276.25、4060.86 毫秒，读 22279、写 9287 字节。Qwen 各一次，A 为 240.71、4463.07 毫秒，读 10381、写 3391 字节。B 为 240.76、5445.55 毫秒，读 37707、写 18219 字节。

## 复现和版本

从项目根目录运行，使用预装依赖、离线镜像和测试专用 Web 构建。各轮均创建独立库、桶和池。用已授权的本机回环模型设置 `AET_TEST_VLLM_PORT`、`AET_TEST_VLLM_KEY_FILE` 和 `AET_TEST_VLLM_CONTAINER`，运行时独占该模型访问计数。

```powershell
$py = '.venv/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
& $py -m pytest -v -p no:cacheprovider --tb=short tests/P1-15/c/test_recovery.py tests/P1-15/b/test_guest.py tests/P1-15/b/test_model.py
& $py tests/P1-15/c/onsite_c.py controlled A A A A A B
& $py tests/P1-15/c/onsite_c.py controlled pending intent summary outage
& $py tests/P1-15/c/onsite_c.py controlled during uncommitted completed sending
& $py tests/P1-15/c/onsite_c.py controlled missing corrupt revoked
& $py tests/P1-15/c/onsite_c.py live A B
```

原版使用单独的 d6bb697 工作树，只复制 [onsite_c.py](onsite_c.py) 到相同路径，运行 `controlled A A A A A --baseline`。原版预期 5 次无法续答，日志中的 PASS 只表示复现了该缺口。

候选使用 0016 注册迁移和 0017 恢复迁移，应用代码为 be50083。每次日志的 `environment.source_lf` 记录实际源码摘要。受控复测基于 dabab35 加数据库到期等待，随后在 64d658b 固化该等待。真实模型复测和接管断点使用 64d658b。上传、完整性断点使用 f211d1e。单测对应 b0003c5。后续集成迁移和页面事件验证另记。

[失败索引](failures.jsonl)对应[首次空领](first-attempt.jsonl)、[提前检查到期](before-expiry.jsonl)、[回收计数](collection-first.jsonl)、[单测提前抢占](unit-before-expiry.jsonl)。[初次 Qwen 记录](live-initial.jsonl)在进一步约束预算和文件保留前采集，正式结果采用上面的复测。
