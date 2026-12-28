# X30 预算和无限期等用户

## 重启和操作

[实际等待记录](server/observed.jsonl)来自隔离的 PostgreSQL、RustFS、回环 HTTP 模型和真实 AgentScope Sandbox。原进程在提问后退出。新进程恢复数据库和对象，重新登录，再从原问题继续。未调整时钟的等待为 38,352.629 秒，约 10 小时 39 分。主动时间在挂起和重启后都是 10,572 毫秒，活动槽数为 0。第一次尝试以第二代租约继续，模型只再收到一次请求。此记录未满 24 小时。

[浏览器记录](web/proof.jsonl)使用 Chromium 161 和生产构建。两个独立的新环境各恢复同一份原始档案，只在临时库内把等待时间延长 25 小时。截图中的 35 小时 38 分包含模拟时间。未使用业务数据或公网模型。

| 操作 | 结果 |
| --- | --- |
| [查看问题](web/waiting.png) | 原问题可答。四类时间、目标及尝试剩余时间、剩余重试次数均可见。 |
| [提交回复](web/replies.png) | 模型收到“华北”，同一任务的第一次尝试完成，剩余重试仍为 3 次。 |
| [取消任务](web/cancel.png) | 待办消失，不能再次领取，没有新增模型调用。回答和取消后重投旧问题均返回 409。 |
| [展开停止记录](web/expired.png) | 超过 15 分钟未领取的任务显示“执行前”和“排队时间耗尽”。 |

## 服务端与调度

[服务端记录](server/proof.jsonl)使用新的隔离环境。挂起期间任务占用 0 个槽，Sandbox 已销毁，另一个目标完成。主动时间保持 3,764 毫秒。恢复后仍是第一次尝试，工具结果和最终回答各计一步。另一组委派用例中，子任务提问期间根保持活动，兄弟正常完成。取消后旧问题返回 409。

并行区间并集为 704 毫秒，两尝试合计 1,309 毫秒。同步模型响应延后时主动时间增加 481 毫秒。模拟外部挂起期间该尝试主动时间不变。脚本还检查了默认限额、排队与主动超时、重试取消、连续三次空决策拒绝再决策。外部作业只验证挂起计时。

同一数据库、同一任务类型交替五轮，计时从扫描到领取。每次均核对目标和唯一活动租约。主线使用 `d6bb697` 的 `queue.py`，其余代码及数据库结构与本次相同。主线中位数为 84.82 毫秒，本次无预算为 73.16 毫秒，有预算为 70.83 毫秒。主线范围为 76.04 至 95.74 毫秒，有预算范围为 20.91 至 91.89 毫秒。样本波动大于中位数差异，未见超过 1.2 倍排查线的回归，不能据此推断调度加速。

## 离线复跑

使用已安装项目依赖和 Playwright Chromium 的 Python 环境。预置测试用 PostgreSQL、RustFS 和 amd64 AgentScope 2.0.13 镜像。将 `AET_TEST_RUNNER_IMAGE` 设为后者的完整 sha256 镜像 ID。非默认 Docker 上下文还需设置 `AET_TEST_DOCKER_CONTEXT`。保留 Python 断言。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
New-Item -Type Directory -Force .runtime/P3-04 | Out-Null
git show d6bb697:app/scheduler/queue.py | Set-Content -Encoding utf8 .runtime/P3-04/main_queue.py
$env:AET_TEST_MAIN_QUEUE = (Resolve-Path .runtime/P3-04/main_queue.py).Path
python tests/P3-04/server/budget.py
npm --prefix web run build
python tests/P3-04/server/retained_wait.py park
```

`park` 只在本机的 `.runtime/P3-04` 中保存一次性测试账号、回环凭据、临时库和对象。不要提交或传输该目录。把下方的目录替换为本次输出的归档目录。每次回放使用新容器，原档案只读。默认验证在未满 24 小时时返回 2。提前观察使用 `--smoke`，只记录实际已过时长。

```powershell
$archive = '.runtime/P3-04/wait-<归档编号>'
python tests/P3-04/web/clock.py $archive
python tests/P3-04/server/retained_wait.py verify $archive --smoke
python tests/P3-04/server/retained_wait.py verify $archive
```
