# P6-04 离线物料复验

## 生成与校验

在受信备料机上按[生产部署说明](../../deploy/compose/README.md)准备两种架构的应用、网页、PostgreSQL、RustFS 和 Sandbox 镜像。备料机需能运行目标架构应用镜像，以核对其中的 Docker CLI。核对当前源码、API 和锁文件都属于同一发行版。确认 `ops/production/` 中的运维脚本、`docs/runbooks/` 中的五份说明及 `tests/system/offline/field.sh` 齐全，应用镜像含本批 `ops.onboarding`。默认输出为 `.runtime/p6/dist`。重新打包时用 `--out` 指定新的输出根目录，不覆盖旧批次。

```sh
python -m contracts.export --prefix /aet --out .runtime/p6/api/site
python deploy/offline/build.py amd64 --api .runtime/p6/api/site
python deploy/offline/build.py arm64 --api .runtime/p6/api/site
sh tests/P6-04/check.sh .runtime/p6/dist/kylin-amd64
sh tests/P6-04/check.sh .runtime/p6/dist/kylin-arm64
python tests/P6-04/imports.py .runtime/p6/dist/kylin-amd64
python tests/P6-04/imports.py .runtime/p6/dist/kylin-arm64
```

在同架构的 Linux 测试机上再运行 `python3 tests/P6-04/imports.py .runtime/p6/dist/kylin-amd64 --resume`。ARM64 使用对应目录。该检查用真实 Docker 引擎和未改动的安装脚本，只把镜像读写引向独立测试标签，并在导入第三包前中断。检查三次命令的退出码为 17、0、0，导入数量为 2、3、0。

Windows 上用 `wsl.exe -- sh` 替换上面的 `sh`。原生 AMD64 续装复测使用 `wsl.exe -- python3`。备料阶段需要本项目 Python 环境。生产机依照[首次安装说明](../../docs/runbooks/install.md)操作。将每个目录的字节总数和 `SHA256SUMS` 摘要通过单独的可信渠道交付。

- X51-04a。备料机检查每个 tar 的 OCI 平台清单、配置摘要、标签、系统和架构。配置摘要与平台清单摘要是两个字段。通过 `--network none --pull never` 核对应用内 Docker CLI 与指定架构的备料文件。
- X51-04b。对完整介质的独立副本注入缺少 runner、平台不符、同长度字节损坏和缺少配置脚本。使用受控 Docker 命令记录器和已有安装标记，要求四次均在接触 Docker 或改动安装目录前拒绝。
- X51-04c。受控导入在第三个分包前中断，第二次准备只导入余下三包，第三次导入零包。核对全部五个镜像和所有密钥、配置摘要。此项模拟主机架构和引擎，不能替代目标机实装。
- X51-04d。导入计时使用真实引擎。测试只改 tar 中的测试标签，避免覆盖共用引擎的生产标签。各架构串行运行五轮，每轮用进程时钟累计五次 `docker image load` 的耗时，逐项核对平台清单摘要，记录同一时间段引擎的 image pull 事件。每轮只移除测试标签。已有内容层可能命中缓存，样本不代表冷机解压或启动。繁忙的共享引擎如发生无关拉取，应在独占时复测。

## Windows 真实问答

使用未占用的项目名、端口、空库、空桶和新会话。在工程根目录用 PowerShell 执行以下操作。首轮按提示设置临时密码。复验浏览器需要本机 Playwright 和 Chromium。

```powershell
$media = '.runtime/p6/dist/windows-amd64'
& "$media/start.ps1" -Action Verify
& "$media/start.ps1" -LocalQwen -Project aet-demo -Port 18080
& "$media/demo.ps1" -Project aet-demo
& "$media/start.ps1" -LocalQwen -Project aet-demo
python tests/P6-04/reopen.py 18080 .runtime/p6/reopen.png
docker logs aet-demo-init-1
docker logs aet-demo-worker-1
docker exec aet-demo-postgres-1 psql -U aet -d aet -XAt -c 'select outcome,count(*) from model_call group by outcome'
```

- X51-04e。所有者首次设置前使用错误密钥，预期 403 且 `system/info` 仍要求安装。正确密钥建号后重复提交应返回 409。重跑启动命令，初始化输出新增迁移 0，桶就绪，配置和密钥摘要不变。
- X07-04、G06-04。通过内网 HTTPS 发布空间模型，绑定单个验证专家。记录真实服务的两次工具验证和一次任务推理。核对任务成功、账本一条完成、回复为 7。关闭会话后重新登录，重开并刷新复核同一结果，账本不新增。保留脱敏截图。另行验证预置专家分发、受邀成员和撤权恢复。
- 一次性密钥、登录密码、模型令牌和私钥不得写入证据。结束后只停止本次项目及其专属模型，保留已有环境。

## 本地记录

基线 `da361aa` 没有同类 Compose 离线导入路径，记录首组样本，不作加速判断。开发机为 Windows 11 x64 10.0.26300、PowerShell 7.6.9、WSL 2、Docker Desktop Linux AMD64 29.10.2、Compose 5.8.1。证据目录为 `.runtime/p6/media/`。

- 隔离项目 `aet604cand` 使用应用 `p6-90` 与网页 `p6-test` 的独立标签。首次安装应用 90 项迁移，重复初始化为 0。错误密钥 403，重复设置 409。答复、重开和刷新均为 7。核对 `candidate-init.log`、`candidate-reinit.log`、`candidate-env*.txt`、`candidate-setup.txt`、`candidate-demo.log`、`candidate-qwen.log`、`candidate-db*.log` 和 `candidate-reopen.png`。
- 隔离项目 `aet604rc` 使用预备镜像 `p6rc` 和同机私有 CA 的 Qwen3.5-9B。新建数据库与对象桶后再次完成设置、单专家问答和浏览器复核。从启动到重开观察到 0 次镜像拉取。见 `aet604rc-*.log` 和 `aet604rc-reopen.png`。
- 验证使用独立空项目和新浏览器配置。未重装 Windows。麒麟双架构断网空机实装、跨环境恢复和现场模型由 P6-05 单独记录。
- 首版 AMD64 `p6.0` 在本机 Docker 上实测中断续装，三次导入 2、3、0 包，最后五项均已就绪。见 `resume-amd64.jsonl`。五轮导入中位 8,095.3 毫秒，范围 7,664.1 至 9,933.5 毫秒。每轮五个镜像摘要匹配，拉取均为 0。见 `first-import-amd64.jsonl`。这些样本早于最终现场脚本和运维文档追加，交付介质须按本页命令重测。
