# 断网安装及首次问答

## 选用介质

麒麟 x86-64 使用 `kylin-amd64`，麒麟 ARM64 使用 `kylin-arm64`。生产部署只用 Docker Compose。Windows x64 开发演示使用 `windows-amd64`。不要混用不同目录的分包。

要求现场已有受信任的 Linux Docker 引擎、cgroup v2 和 Docker CLI，支持 `docker image inspect --platform`。Compose 须支持 `start_interval`、`up --wait` 和 `--pull never`。备好 POSIX shell、GNU coreutils、grep、awk、cmp 和 curl。执行池会挂载 Docker 套接字，请使用专用引擎和独立的部署账号。生产主机无需 Python、项目源码或包仓库。

从可信渠道取得与本批介质配套的 `SHA256SUMS` 文件摘要。先运行 `sha256sum SHA256SUMS` 对照该摘要，再运行 `sha256sum --strict --check SHA256SUMS`。Windows 可用 `Get-FileHash SHA256SUMS` 和 `wsl.exe -- sha256sum --strict --check SHA256SUMS`。摘要不符时不要执行介质上的脚本。

- `images.tsv` 按列记录分包名、镜像引用、平台清单摘要、分包字节数和配置摘要。每个分包是一个独立 tar。前端、应用、Sandbox、PostgreSQL 和 RustFS 均在包内。
- `dependencies/` 保留 Python 与 Sandbox 依赖锁、前端锁和应用内 Docker CLI 的版本与摘要。所有运行依赖已经装入镜像。不要在现场执行 npm、pip 或镜像拉取。
- `api/index.html` 可直接离线打开。同目录含 OpenAPI 文件。`examples/` 含调用示例及代理配置。
- 首次预置分发见 [onboarding.md](onboarding.md)。换版、日常运维和恢复分别见 [upgrade.md](upgrade.md)、[operations.md](operations.md) 和 [restore.md](restore.md)。介质根目录的 `field.sh` 用于现场演练。
- 模型由现场提供。事先准备可达的内网模型服务、匹配证书的域名、端口、批准网段、私有 CA、有效凭据、模型 ID、上下文上限与输出上限。与模型服务方确认工具调用和流式响应能力。模型权重、业务数据及现场凭据不随包交付。

## 在麒麟安装

1. 在**介质目录**执行以下命令。使用后续固定不变的独立安装目录。其末级名称决定 Compose 项目名，不能和同一引擎上的其他项目或旧数据卷重名。

   ```sh
   sh install.sh verify
   sh install.sh prepare /srv/aet-prod
   ```

   `verify` 仅检查介质。备料机可加 `amd64` 或 `arm64` 指明待验介质。`prepare` 检查主机和引擎架构，导入五个分包，生成配置和密钥。只需导入时用 `sh install.sh import`。导入中断后重跑原命令，已存在且摘要一致的镜像显示 `Present`。缺包、架构不符、校验失败或同名镜像冲突时停止。修复分包或选择正确的引擎，不要清理现有卷。

2. 将现场 CA 的 PEM 证书写入 `/srv/aet-prod/secrets/ca.pem`。编辑 `/srv/aet-prod/.env`。按现场授权替换下例的域名和网段，保留容器内证书路径。令牌仅在页面录入。

   ```dotenv
   AET_MODEL_TARGETS='[{"id":"intranet","label":"内网模型","base":"https://models.example.test/v1","networks":["10.1.2.0/24"],"ca_file":"/run/secrets/ca.pem"}]'
   ```

   默认只绑定 `127.0.0.1:8080`。供成员访问时在内网代理终止 TLS，保留原始 Host 和 `/aet/` 路径，关闭流式响应缓冲，设置 `AET_SCHEME=https`。仅允许可信代理到达上游。若修改 `AET_PORT`，同步替换以下命令中的端口。

3. 在介质目录执行以下命令。初始化服务会创建 RustFS 桶、应用 PostgreSQL 迁移、安装角色授权并配置执行池。

   ```sh
   sh install.sh start /srv/aet-prod
   curl -fsS http://127.0.0.1:8080/aet/healthz
   curl -fsS http://127.0.0.1:8080/aet/readyz
   ```

   两个探针都应返回 200。重跑 `start` 保留原始密钥和配置。在安装目录检查 `docker compose logs init`，重复初始化应显示本次迁移数量为 0 且存储就绪。缺少已有密钥时从可信备份恢复，不要重新生成。仅在新环境执行首次安装，换版与恢复须使用配套运维流程。

## 首次登录、分发和邀请

1. 部署人员通过可信渠道将安装目录下的 `secrets/setup_key` 交给首位所有者。打开 `/aet/`，输入邮箱、密码和安装密钥。完成后安装密钥失效。不要把密钥写入工单、命令参数或日志。
2. 管理员切换到公共空间，在**空间模型**中选择**导入模型**。选批准的供应商，填写准确的模型 ID、协议、窗口、输出限制与访问密钥。保存草稿，依次选择**验证模型**和**发布模型**。核对两次验证请求和只读工具结果。点击**绑定测试专家**后试发一问，向服务方核对实际请求号和用量。
3. 如需分发组织预置专家，管理员切换到个人空间，使用本次获准的专用模型建立原生专家并绑定固定版本。试跑后发布版本。在预置分发页选择**分发版本**，指定来源版本和公共空间，选择**预览依赖和范围**。核对依赖、覆盖范围和凭据权限后确认分发。公共空间的模型接入用于成员直接绑定，与组织预置分发分开管理。
4. 在**注册与邀请**中确认允许注册，按受邀邮箱和成员角色生成邀请码。通过可信渠道离线交给本人。邀请码 24 小时内仅能使用一次。成员用匹配邮箱注册，进入公共空间。已有账号加入其他空间时，在对应空间邀请该账号，对方在 24 小时内重新登录。
5. 用新成员会话确认落地空间、预置专家和版本。无需个人模型密钥即可发送首问。关闭后从最近对话重开。用同一任务号核对答复、模型请求次数和账本。没有真实模型时记录未验证。

部署端也可依照 [首次安装后分发组织预置专家](onboarding.md) 使用容器内的 `ops.onboarding` 完成初设、验证、绑定、发布、分发与邀请。工具仅从标准输入读取现场配置。成员只获得预置专家的执行权。停用模型、撤回授权和恢复的演练都使用独立测试项目。

## 在 Windows 演示

使用 PowerShell 7.2 以上版本、WSL 2 和已开启 WSL 集成的 Docker Desktop Linux 引擎。确认 Windows 与 WSL 指向同一引擎。在介质目录执行命令。每个 `-Project` 使用 WSL 的 `~/.local/share/aet/<项目名>`，首次安装时可指定 `-Port`，默认 18080。

本机模型演示还需要可用的 NVIDIA GPU、WSL 中的 Bash 和 OpenSSL，以及事先放在 `~/work/models/Qwen3.5-9B` 的模型。预置 `qwen.sh` 指定的 vLLM 镜像，AMD64 清单为 `sha256:c2e25b009b8319d13555ef770547208444d6d5d8ab6eed6ef407871863a32ec1`。脚本只读挂载权重，为独立项目生成 30 天有效的演示证书，使用私有 Docker 网络，不向宿主发布推理端口。

```powershell
./start.ps1 -Project aet-demo -LocalQwen
./demo.ps1 -Project aet-demo
```

输入演示登录密码。脚本用一次性密钥初始化所有者，复测重复设置被拒绝，验证并发布模型，绑定一个空间验证专家，再提交“三加四等于几”。看到答复 7 后，使用 `owner@example.test` 和刚才的密码在浏览器登录，重开该对话。重复运行演示会登录原账号并发出一次新提问。

如果使用现场内网模型，先执行 `./start.ps1 -Action Prepare`，在 WSL 的安装目录配置证书和模型目标，再执行 `./start.ps1`。用浏览器按上节步骤操作。开发演示结束后执行 `./start.ps1 -Action Stop -LocalQwen`。未启动本机模型时省略 `-LocalQwen`。停止保留配置和数据。

## 定位失败

| 现象 | 处理 |
|---|---|
| 验证失败、TLS 或凭据错误 | 部署方核对容器内 DNS 的全部地址、允许网段、域名、证书有效期、CA 和模型服务。管理员核对模型 ID、协议、令牌权限、工具能力与窗口。按请求号排查，不输出令牌。 |
| 看不到模型或专家 | 成员核对当前空间及资格。管理员核对分发范围、模型与专家的确切版本、停用状态和空间授权。修复后用同一成员重开。 |
| 已绑定模型停用或授权撤回 | 管理员恢复授权，核验并重新绑定有效版本。旧任务不能自动换用同名版本。先检查原任务和原请求号，避免重复提交。 |
| 存活探针正常、就绪探针 503 | 在安装目录运行 `docker compose ps`、`docker compose logs init worker` 和 `sh release.sh status`。查看运行状态中的队列、槽、租约和准入。检查对象桶、Sandbox 镜像与架构。恢复资源后再测就绪探针。 |
| 本机 Qwen 未启动 | 核对权重路径、GPU 余量、镜像摘要、演示证书和 Docker 网络。只停止本次演示项目。首次编译可能需要数分钟。 |
