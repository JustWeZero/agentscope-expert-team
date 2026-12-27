# 独立 Sandbox 执行池

仅在受信执行机启动。控制面和任务容器均不配置 Docker 管理权限。[池进程](../../app/sandbox/__main__.py)需要仓库锁定的 Python 3.12 环境、Docker CLI、Linux 容器引擎和本目录下完整的 [guest.py](guest.py)。容器只用 Python 标准库和镜像自带的 Shell 程序。此版本不载入 AgentScope，不执行用户提供的代码。

## 备料与检查

1. 部署方按架构在备料环境准备下表对应的 Python 3.12.16 slim 内容和索引。固定引用为 `python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b`。离线介质须保留按索引寻址的能力。单独重打标签不满足检查。
2. 核对池程序、guest.py、镜像、Docker、containerd、OCI 运行时与本机依赖。将 Docker 上下文绑定到专用引擎。引擎须支持 cgroup v2、seccomp、tmpfs、PID 和网络命名空间。CLI 须支持 `docker image inspect --platform` 并能返回平台清单 Descriptor。池拒绝自动拉取。
3. 为每个池分配一个随机 UUID，为每个槽另外分配稳定的 UUID。将二者保存在部署配置中。重启沿用原值，每个槽只启一个进程。清理服务与池使用同一引擎、上下文及池编号。

| 平台 | 平台清单摘要 | 执行方式 |
|---|---|---|
| linux/amd64 | `sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217` | Windows x64 使用 Docker Desktop Linux 引擎。麒麟 x86-64 使用原生引擎 |
| linux/arm64/v8 | `sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35` | 麒麟 ARM64 使用原生引擎。跨架构实验才显式传 `--emulate` |

以下命令从仓库根目录执行。首次在独立开发池检查可用性时生成编号并保留输出。生产配置从部署文件读取固定编号。

```powershell
$pool = [guid]::NewGuid().ToString()
$slot = [guid]::NewGuid().ToString()
Write-Output "$pool $slot"
uv run --frozen python -m app.sandbox check --context desktop-linux --pool $pool --slot $slot --arch amd64
```

成功返回引擎版本、平台摘要、已删除的探测容器 ID 和内核观测值。失败返回 `executor_unavailable` 和非零退出码。先检查上下文权限、离线镜像和内核能力。Linux 示例使用已配置的环境变量和预装的池端 Python。目标机离线包由 P6 交付。

```sh
python -m app.sandbox check --context default --pool "$POOL" --slot "$SLOT" --arch "$ARCH"
python -m app.sandbox watch --context default --pool "$POOL" --arch "$ARCH"
```

## 启动与停止

先在独立数据库应用 [0005](../../db/migrations/0005_sandbox.sql) 及已有角色授权。按[调度协议](../../docs/design/executor.md)配置私有调度进程。为隔离实验空间显式设置 `queue_policy.isolation='sandbox'`。部署方注入独立随机 `SANDBOX_KEY`，只交给调度和池端。禁止与验证探针的 `WORKER_KEY` 共用。池端不需要数据库、用户凭据或项目 `.env`。

由进程管理器独立守护一个 `watch`，并为每个槽建立一对私有管道启动 `serve`。下面的两行分别对应两个进程。调度地址须指向受信回环或受保护的私有端点。

```powershell
uv run --frozen python -m app.sandbox watch --context desktop-linux --pool $pool --arch amd64
uv run --frozen python -m app.sandbox serve --context desktop-linux --pool $pool --slot $slot --arch amd64 --url http://127.0.0.1:9010
```

`serve` 的调用方是池内受信驱动。禁止把标准输入直接接到 HTTP、用户消息或模型输出。每行一个 JSON 请求。首行输出 pid、holder 和实测就绪信息。后续响应只有 result 或 error。协议见 [dispatch](../../app/sandbox/__main__.py) 和[真实驱动](../../tests/P1-10/isolation.py)。

- `claim` 领取并启动一项，空队列返回 null。驱动按租期主动发送 `renew`，只读核验和心跳不续租。没有有效进展时停止续租。不得将票据交给容器。
- `open` 用本代 ticket 创建环境，返回 handle 与检查结果。可附可信 pin 和 Base64 文件字节。只允许独立授权的文件副本。没有宿主挂载接口。
- `write`、`read`、`shell` 都要传 handle。命令仅有 pwd、instance 和 sha256。单个文件至多 256 KiB。
- `release` 删除本分配，允许在当前有效租约上重建。它不提交业务终态。`finish` 在仍持有有效环境时先复核并销毁，再请求任务完成。P1-10 只用它结束已核验的实验负载。真实步骤的完成规则由 P1-12、13 接入。
- 关闭管道会停止该槽，销毁环境并注销健康登记。故障时未完成的租约自然到期。清单不可读时保留故障状态。恢复引擎后让 `watch` 扫描，或在相同上下文执行 `reap` 单次扫描。复查 `docker --context desktop-linux ps -a --no-trunc --filter "label=aet.pool=$pool"`。不要按容器名称、前缀或全局清理。

双架构的 Windows 验证与麒麟实机状态见[验收记录](../../tests/P1-10/README.md)。
