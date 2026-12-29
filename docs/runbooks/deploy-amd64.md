# AgentScope 专家团队 · 离线部署手册

适用于 P6 · p6.0 · Linux x86_64 / amd64 · 数据库 0090 · Docker Compose

## 01　交付范围与部署路线

本手册供负责安装、网络接入和运维的人员使用。目标是在一台独立的 x86_64 Linux 主机上，从离线介质启动双执行池，由受邀成员使用内网模型完成第一次问答。生产目标为麒麟 x86-64，实际放行需在目标机完成第 8 节检查。文中路径可替换，后续命令要沿用同一组路径。

### 解压后先认清三个目录

| 目录 | 示例路径 | 管理方式 |
|---|---|---|
| 交付根目录 | `/opt/aet-p6-amd64` | 原样留存，有两本手册和校验清单。下级 `media/` 是安装介质。 |
| 站点目录 | `/srv/aet-prod` | 首装自动生成。含站点配置、密钥和脚本。固定路径，限制读取。 |
| 备份目录 | `/mnt/secure/pair-001` | 在独立加密存储上为每次冷备分配新目录。严禁随包分发。 |

### 从浏览器到模型的请求路径

浏览器经内网 HTTPS 代理访问 `/aet/`。Web 容器提供页面并转发 API 和事件流。API 记录请求，调度服务派发任务，主池与副池按路由和可用槽执行，按需创建 Sandbox。PostgreSQL 保存业务状态，RustFS 保存对象。对外只需开放批准的 HTTPS 入口。

| 包内镜像 | 在 Compose 中的用途 |
|---|---|
| `aet/web:p6.0` | web，静态页面和反向代理 |
| `aet/app:p6.0` | init、api、scheduler、worker、worker-secondary |
| `aet/runner:p6.0` | 按任务启动的隔离环境，通常不会出现在常驻服务列表中 |
| `aet/postgres:p6.0` | postgres，数据卷 pgdata |
| `aet/rustfs:p6.0` | rustfs，数据卷 objects |

**首次安装**按第 2 至 5 节执行，再用《使用手册》完成首问。**已有数据**先读第 6 至 7 节，禁止将新站点直接指向旧卷。**交接**按第 8 节记录。双池位于同一台主机，主机故障仍会影响两池，需另备同架构恢复机。

## 02　主机准备与离线校验

### 上机前准备

- 主机已具备 Linux Docker Engine、Docker CLI、Compose 插件和 cgroup v2。执行账号能使用专用引擎，worker 需要访问 `/var/run/docker.sock`。核对主机时钟、内网 DNS 和磁盘余量。包内没有操作系统、Docker 安装程序、模型权重、站点证书或业务凭据。
- 现场准备 POSIX sh、GNU coreutils、awk、grep、sed、cmp、tar、gzip、curl。引擎和 CLI 支持按平台检查镜像，Compose 支持 `start_interval`、`up --wait`、`--pull never`。现场无需构建镜像或安装 Python、Node.js。
- 预留归档、解压目录、Docker 镜像与卷、并发 Sandbox 临时文件和至少一次完整冷备的空间。按业务量另做容量规划。下列命令在同一终端执行，安装目录和解压目录应未被占用。

```sh
uname -m
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
docker info --format '{{.CgroupVersion}} {{.DockerRootDir}}'
docker compose version
docker image inspect --help | grep -- --platform
docker compose up --help | grep -E -- '--wait|--pull'
docker compose ls -a
docker volume ls
df -h /opt /srv
```

前三项应分别包含 `x86_64`、`linux/amd64`、`2`。确认没有同名项目或遗留的 aet-prod 卷。检查当前 Shell 中是否导出了 AET、COMPOSE 或 TASK_ADMISSION_OPEN 同名配置，避免覆盖站点文件。

### 验证后再执行脚本

从独立可信渠道核对压缩包 SHA-256。将压缩包和同名 .sha256 文件放在一起，进入该目录。以下每条命令都应成功，任何校验失败都要停止并重新取得对应文件。

```sh
sha256sum -c aet-p6-amd64.tar.gz.sha256
tar -xzf aet-p6-amd64.tar.gz -C /opt
cd /opt/aet-p6-amd64
sha256sum --strict -c SHA256SUMS
cd media
sh install.sh verify
```

根清单覆盖手册、版本说明和原始介质清单。安装脚本再核对介质内每个文件、分包大小、架构和镜像名。`verify` 不写入 Docker 引擎。

## 03　导入镜像与配置双池

### 准备独立站点

```sh
cd /opt/aet-p6-amd64/media
umask 077
sh install.sh prepare /srv/aet-prod
cd /srv/aet-prod
docker compose --profile secondary config --services
```

`prepare` 校验全部介质，按 postgres、rustfs、runner、app、web 顺序导入，再生成站点。首次导入显示 Imported，相同摘要显示 Present。中断时在介质目录重跑原命令。只需预载镜像时执行 `sh install.sh import`。同名镜像摘要不同会停止，先查明占用方，禁止覆盖业务镜像。

### 编辑站点 .env

使用受保护的编辑器，保留原有值，只修改对应行。若使用双池，新增一行 `COMPOSE_PROFILES=secondary`。默认未设置时只有主池。完成后用 `docker compose config --services` 确认存在 worker-secondary。项目名默认来自站点目录末级名称。

| 项目 | 建议设置及注意事项 |
|---|---|
| AET_ARCH、AET_VERSION | 保留 amd64 和 p6.0。禁止直接改成外部镜像标签。 |
| AET_BIND、AET_PORT | 默认 127.0.0.1、8080。与本机代理上游一致。冲突时改端口，同步改探针。 |
| AET_POOL、AET_SLOT 及 SECOND 两项 | 首次随机生成。保留四个原值，防止历史路由或租约失去对应关系。 |
| AET_SCHEME | 本机回环测试用默认 http。经 HTTPS 代理访问设为 https。 |
| AET_MODEL_TARGETS、AET_MCP_TARGETS | 初始均为空数组。按第 4 节配置模型，只授权业务所需的外部服务。 |
| TASK_ADMISSION_OPEN | 初始 1。日常排空和恢复使用 release.sh，另核对数据库准入状态。 |
| AET_SLOW_MS、AET_TRACE | 默认 15000 毫秒、0。需要追踪时短期开启 1，完成排查后恢复。 |

**密钥保管**　不要将 .env、secrets、安装密钥或完整的 Compose 配置输出附在工单里。配置已存在而密钥缺失时从同一站点的可信备份恢复。保持脚本设置的文件权限，尤其保留 RustFS 对两个访问密钥文件的读取权限。

## 04　内网模型与 HTTPS 入口

### 把允许连接的模型服务写入站点

向模型服务方索取 HTTPS 基址、所有解析地址对应的批准网段、PEM 格式 CA 链、模型 ID、协议、上下文与最大输出限制、流式及工具调用能力。模型专用凭据由管理员在模型页录入。以下域名和网段均为示例，部署前替换。

```sh
cd /srv/aet-prod
cp /mnt/trusted/models-ca.pem secrets/ca.pem
test -s secrets/ca.pem
```

将 .env 中 AET_MODEL_TARGETS 整行替换为下面内容。JSON 必须在同一物理行，保留最外层单引号。ca_file 指向容器内挂载位置。PDF 若自动折行，复制时请用 Markdown 原文。

```dotenv
AET_MODEL_TARGETS='[{"id":"internal","label":"内网模型","base":"https://models.example.test/v1","networks":["10.1.2.0/24"],"ca_file":"/run/secrets/ca.pem"}]'
```

核对 API 和执行池使用的 DNS。域名须匹配证书，所有返回地址须在准入范围内。模型提供方、自建 CA 或容器 DNS 更改后，重新加载配置并验证。单独替换挂载文件时，在维护窗口重建相关容器，使其读到新文件。

### 在现有 HTTPS 站点增加转发

以下 Nginx 片段放进已配置证书的内网 server 块，代理与 Docker 位于同一主机。将 .env 设为 `AET_SCHEME=https`。应用内置 Web 需要收到完整的 /aet/ 前缀，proxy_pass 的端口后保留无斜杠写法。包内 examples/nginx.conf 演示直连 API，不能原样用于这个 Web 入口。

```nginx
location /aet/ {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 240s;
    proxy_next_upstream off;
    client_max_body_size 8m;
}
```

执行 `nginx -t` 通过后按现场流程重载。浏览器应信任站点证书。检查登录、跳转和长对话增量输出。内置 Web 单次请求上限为 8 MiB，业务接口还可能有单独限制。仅供本机调试时跳过外层代理，使用回环地址与默认 http。

## 05　启动、初设与首问

### 从介质启动，回站点检查

```sh
cd /opt/aet-p6-amd64/media
sh install.sh start /srv/aet-prod
cd /srv/aet-prod
docker compose --profile secondary ps -a
docker compose logs --tail 40 init
curl -fsS http://127.0.0.1:8080/aet/healthz
curl -fsS http://127.0.0.1:8080/aet/readyz
sh release.sh status
sh release.sh smoke
```

启动脚本使用本地镜像，禁止构建和拉取，最长等待 300 秒。双池时七个常驻服务均应健康，init 完成后正常退出，退出码 0。日志中 storage 应为 ready。重跑同版启动命令时新增迁移应为 0。healthz 返回 alive 为 true，readyz 返回 ready 为 true。上述探针无法证明现场模型能正确回答。

### 两种初始化方式，选择一种

初设期间只开放给安装人员。新站点默认允许自主注册，如需限制范围，应在初设后立即到“注册与邀请”保存“仅限邀请”，再开放成员入口。

1. **页面操作**。通过受保护的渠道将站点 `secrets/setup_key` 交给首位所有者。在 /aet/ 填邮箱、密码和安装密钥。完成后核对公共空间及个人空间。按《使用手册》第 6 节验证内网模型，第 7 节发布专家、分发并邀请成员。
2. **引导命令**。按 `media/onboarding.md` 准备权限为 0600 的本地 JSON 文件。由部署账号在站点目录执行下列命令。该流程会验证模型、发布版本、分发至公共空间并签发成员邀请。已初始化时使用原管理员登录。保护临时文件，先核对输出再交给本人。

```sh
umask 077
docker compose exec -T api python -m ops.onboarding install < /root/onboarding.json
docker compose cp api:/tmp/aet-member.invite /root/member.invite
chmod 600 /root/member.invite
```

预期有 `state=published`。邀请码与指定邮箱绑定，有效期 24 小时，仅一次。容器重建前取出临时邀请，兑换后按现场保密流程清理输入和邀请文件。不要把口令、邀请码、令牌放进命令参数。

### 首次业务检查

用独立浏览器会话注册普通成员。在公共空间选择已授权的专家，提问“三加四等于几，只返回数字”。期望答复 7。记录任务号，退出再登录并重开同一对话。核对重开未新增模型调用。首次验证模型的探测请求和首问业务请求分开统计。

## 06　日常值守、排空与故障定位

### 先确定影响范围

```sh
cd /srv/aet-prod
docker compose --profile secondary ps -a
sh release.sh status
docker compose --profile secondary logs --since 15m --tail 100 \
  web api init scheduler worker worker-secondary
```

所有者或管理员进入公共空间的“运行状态”，点“刷新”。对照在线池、健康槽、路由、最老排队时间和租约。status 中 accepting 表示是否允许新任务，leases 是活跃租约，queued 是排队数，expired 是到期运行项，waiting、jobs、exceptions、unknown 分别用于检查等待、在跟踪作业、异常和待核实操作。取证前脱敏。

| 现场现象 | 建议按顺序检查 |
|---|---|
| 首页 404 或 502 | 确认带 /aet/，直测本机探针，再核对代理前缀、端口、Host、上游和 API 状态。 |
| init 非零退出 | 查 init 日志，确认 PostgreSQL、RustFS 健康、密钥完整、磁盘可写。保留原卷，修复后同版重跑。 |
| 存活 200，就绪 503 | 查看是否主动排空、路由是否指定离线池、槽位及存储是否健康。副池在线也可能无法接替固定主池。 |
| 模型列表为空或验证失败 | 查站点目标、CA、所有 DNS 地址、工具及流式能力。再核对空间、协议、凭据和发布状态。 |
| 页面长时间无增量 | 核对外层代理缓冲和超时，查原任务、模型耗时与队龄。优先查询收据，避免重复提交。 |
| Sandbox 无法启动 | 查 runner 镜像平台及摘要、Docker 套接字挂载、cgroup、磁盘和 worker 日志。 |
| 检查到未知写入 | 记录原操作号和对端受理情况，走核实流程。禁止以重发写请求试探是否成功。 |

### 维护窗口

在站点目录执行 `sh release.sh drain`，核对 accepting 为 false、leases 为 0。超过 150 秒应保持关闭并排查。排空期间保留查询、补答、取消、回执与回调通道。需要停站时先隔离其他写入者，再执行 `docker compose --profile secondary stop`。禁止删除数据卷。

维护完成后按第 7 节的启动与恢复准入流程操作。确认业务接口可用再恢复外部流量。只验证过存活时不能宣布业务可用。

## 07　冷备、恢复与版本切换

### 冷备会停服

安排维护窗口，记录任务、外部操作号和版本，隔离外部流量、回调及其他写入者。备份父目录应已挂载并受保护。目标子目录必须尚不存在。

```sh
cd /srv/aet-prod
sh backup.sh save /mnt/secure/pair-001
sh backup.sh check /mnt/secure/pair-001
sha256sum /mnt/secure/pair-001/COMPLETE
```

脚本排空、停止服务并归档两卷及配置。保存 images、state.json、postgres.tar、objects.tar、setup.tar、SHA256SUMS 和 COMPLETE 整套文件，另路传递 COMPLETE 摘要。备份含主密钥和业务数据，必须加密托管。中断或缺少 COMPLETE 时保留现场，换新目录重做。只做冷备时跳过下段，在原站点恢复服务。

### 异机恢复

恢复机必须同架构、同镜像，项目名和卷未被使用。原机保持停机。独立核对 COMPLETE 摘要，再在恢复机按第 2 节验证交付包。不要先对恢复目录运行 prepare。

```sh
cd /opt/aet-p6-amd64/media
sh install.sh import
sh backup.sh check /mnt/secure/pair-001
mkdir -m 700 /srv/aet-recovered
cd /srv/aet-recovered
sh /opt/aet-p6-amd64/media/backup.sh restore /mnt/secure/pair-001
cmp restored.json /mnt/secure/pair-001/state.json
```

看到 Pair verified 后只有数据服务运行。若摘要不同，停止切换。核对原机隔离、模型域名、证书、历史池编号和代理端口。启动执行池后旧任务可能继续，务必先完成隔离。

### 启动与恢复准入

在唯一选定的站点目录执行，先核实任务、存储和外部操作，再执行最后两行。

```sh
docker compose --profile secondary up -d --wait --wait-timeout 300 --pull never --no-build
sh release.sh status
sh release.sh smoke
sh release.sh resume
curl -fsS http://127.0.0.1:8080/aet/readyz
```

准入关闭期间 readyz 为 503 属预期。恢复后应为 200。同模式滚动升级与回退见 media/operations.md，涉及数据库模式或默认主管迁移时用 media/upgrade.md。新站点产生写入后，回切旧快照前先逐笔核对增量。

## 08　交付检查表与证据

### 按同一站点、同一操作窗口记录

| 检查项 | 通过条件与建议留存 |
|---|---|
| 主机与介质 | 主机、系统、CPU、引擎和 Compose 版本。外包摘要、原始清单、五个镜像的标签与平台摘要相符。 |
| 断网安装 | 留存开始与结束时间、出口日志和 Docker 拉取事件。无公网下载、无物料遗漏。仅有镜像缓存无法证明已做空机验证。 |
| 启动与重启 | 记录每次启动耗时、init 退出码和新增迁移数。重复启动后配置和密钥不变，原任务仍可读。 |
| 双池与权限 | 两池在线，路由兼容。所有者和组织管理员可查看运行状态，成员无入口，运维请求返回 403。 |
| 模型与业务 | 记录目标编号、专家版本、任务号和调用计数。首问可完成，重开同一答复新增推理 0 次。 |
| 备份及恢复 | 核对 COMPLETE、数据库与对象清单，原机隔离。确认任务、文件、答案与操作号一致，未重复执行。 |
| 故障与回退 | 只在独立演练站阻断池或演练回退。记录排空耗时、旧等待、回调及外部写入次数，核对未决项。 |

### 现场演练与普通安装分开执行

`media/restore.md` 说明如何在麒麟专用空机上用 field.sh 记录 clean、start、save、restore，包含分包中断续装和换机。clean 会拒绝非空引擎。不得为通过检查而清空业务引擎。缺少目标机、真实模型或出口证据时，在报告中保留“未验”并写明原因。

### 交接记录模板

```text
站点 / 操作人 / 复核人 / 日期与时区
系统版本 / CPU / Docker / Compose / cgroup
交付包 SHA-256 / 站点目录 / 项目名 / 入口地址
首次及复启耗时 / 探针 / 池与槽 / 未决数
模型与专家版本 / 首问任务号 / 重开新增调用数
冷备时间及编号 / 恢复机 / 清单比对 / 回退结论
证据保存位置 / 例外与处理人 / 是否允许切换
```

仅交接脱敏记录。站点密钥、浏览器会话、模型凭据、原始任务正文和完整备份单独受控保管。
