# P1-02 隔离实验复现

本目录只用于技术选型。结论、限制和数据解释见[决策](../../docs/decisions/sandbox.md)。脚本会创建临时容器和网络，并强制结束本轮的一个执行进程。仅在本地 Windows 实验机运行。

## 准备

- 使用 Windows x64、Python 3.12、uv、Git 和 Docker Desktop 的 `desktop-linux` 上下文。需要 Linux 容器、cgroup v2 和能按平台检查镜像的 Docker CLI。预先在本机备好[清单](inventory.jsonl)中的 Python 镜像索引和相应架构的内容。脚本按摘要使用现有镜像，禁止拉取。ARM64 另需已可用的仿真支持。
- 使用仓库锁定依赖及 [P1-04](../P1-04/replay.ps1) 的 Windows PostgreSQL 17.12 二进制。若 `tests/P1-04/.runtime/package/native` 不存在，在备料机用 PowerShell 7.4+ 执行 `pwsh -NoProfile -File tests/P1-04/replay.ps1 -PrepareOnly`。首次备料需要 npm 和 tar。实验中只读这份包，复制到本轮目录后再初始化。
- 从仓库根目录运行。无需项目的 `.env`、业务库或常驻服务。脚本使用随机回环端口及新生成的测试账号。每个进程只接收本次实验所需的配置。

```powershell
$env:P102_ARCH = 'amd64'
uv run --frozen python tests/P1-02/lab.py
$env:P102_ARCH = 'arm64'
uv run --frozen python tests/P1-02/lab.py
Remove-Item Env:P102_ARCH
uvx ruff check tests/P1-02
uvx ruff format --check tests/P1-02
```

第二次运行在 x86-64 上仿真 ARM64 用户态，须单独判读。两次计时不要并发。缺架构镜像、运行时或数据库包时保留失败状态。重跑产生新的 `.runtime/<run>/evidence.jsonl`，不会改写归档。

## 判读证据

[lab.py](lab.py) 按同一组请求切换直连与进程池，交替收集性能样本。[slot.py](slot.py) 持有容器和执行票据，[guest.py](guest.py) 在容器内运行固定探针。[live.py](live.py) 复用现有登录、任务和调度服务，在新集群中注入故障。[control.py](control.py) 独立启动 API，记录 Python 子进程审计事件。

| 日志项 | 观察内容 |
|---|---|
| `environment`、`postgres`、`scheduler` | 版本、源码 LF 摘要、运行命令、架构、资源限制、库版本、健康和租约秒数 |
| `X07-01`、`X07-02` | 按数组下标关联身份、标记、进程和容器。每个 `cross` 元素依次为外来身份下标、读、写、导出。每个 `reads` 值依次为退出码、标准输出、错误 |
| `G06-01`、`G06-02` | 依次试他人副本、替换归属、截断、错误步骤。随后检查正确副本和其余五个实例 |
| `bound`、`authenticated_read`、`invalidated`、`handoff`、`takeover` | 实际账号、调度票据、后台进程、同一尝试的事件、权限撤销与到期。拒绝顺序为读取、写入、导出、启动、恢复，另查完成和旧容器读取 |
| `positive`、`dial` 字段、`receiver` | 对同一内部 HTTP 端点的正对照、拒绝和接收端日志 |
| `worker_killed`、`runtime`、`reap`、`offline`、`control_exit` | 终止、清理、拒绝新提交、查询与取消。计数顺序为任务、事件、发件、外部操作 |
| `sample`、`summary` | 原始起止时钟、数据量、文件校验、容器资源及各项最小值、中位数、最大值 |

退出码须为 0。末行须为 `PASS` 且 `shutdown=true`。倒数第二行 `after-final-sweep` 应列出空的容器、网络和卷清单。单次重放后，按首行打印的路径读取本轮编号，独立查询运行时。

```powershell
$dir = Read-Host '本轮输出目录'
$log = Join-Path $dir 'evidence.jsonl'
$run = (Get-Content -LiteralPath $log -TotalCount 2 | Select-Object -Last 1 | ConvertFrom-Json).run
if ($run -notmatch '^[0-9a-f]{32}$') { throw '缺少有效的实验编号' }
$filter = "label=aet.p102.run=$run"
docker --context desktop-linux ps -a --no-trunc --filter $filter
docker --context desktop-linux network ls --filter $filter
docker --context desktop-linux volume ls --filter $filter
```

清理按随机标签、角色和完整 ID 定位。容器工作文件只在 tmpfs 中，实验没有创建 Docker 卷。正常结束或抛出异常时由外层清理。若连实验驱动进程也被强杀，自动清理无法保证。先按该轮清单核实持有者、租约、进程和资源，禁止全局清理或按名称前缀删除。

[基线](main.jsonl)记录变更前工作树和前置提交。[首次错误观测](before-event-filter.jsonl)只用于定位事件查询错误。[AMD64 首次全量运行](amd64-first.jsonl)和 [ARM64 接收端未就绪记录](before-receiver-ready.jsonl)保留于修正监听等待之前。两份正式归档分别为 [AMD64](evidence.jsonl) 和 [ARM64 仿真](arm64-emulated.jsonl)。[决策记录](decisions.tsv)列明各项取舍。
