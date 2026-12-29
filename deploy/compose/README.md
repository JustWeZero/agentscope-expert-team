# 生产 Compose 部署

## 备料机

在联网的专用 Linux 构建机上准备 Python 3.12、uv、Node.js、npm、curl、dpkg-deb 和支持平台清单的 Docker。分别运行 `sh ops/production/prepare.sh amd64` 和 `sh ops/production/prepare.sh arm64`。跨架构构建时需预装 binfmt。脚本按固定摘要准备基础镜像，按锁文件校验 wheel，构建 Sandbox、应用与网页，从应用镜像断网导出 API，在空目录 `.runtime/p6/dist/` 下生成对应介质。保存构建输出中的清单摘要，通过可信渠道交给现场。不要将本地配置、测试目录或备份带入介质。以下为分步构建方式。

应用和网页使用同一源码版本。按架构准备镜像、Docker CLI、锁定的 Linux 依赖包和 npm 缓存。将生产依赖清单 `requirements.txt`、对应 wheel、Linux 版 `docker` 放入 `deploy/compose/offline/amd64/` 或 `arm64/`。在仓库根目录执行下列命令。

```sh
sh deploy/compose/build.sh amd64
```

ARM64 使用 `sh deploy/compose/build.sh arm64`。脚本只构建应用和网页。与离线安装物料一同提供同架构的 PostgreSQL、RustFS 和 Sandbox 镜像。每套五个镜像的仓库分别为 `aet/app`、`aet/web`、`aet/postgres`、`aet/rustfs` 和 `aet/runner`。AMD64 标签为 `p6.0`，ARM64 标签为 `p6.0-arm64`。保留 runner 的平台清单、版本标签和内容摘要。

## 首次启动

使用专用 Linux Docker 引擎、cgroup v2、可按平台检查镜像的 Docker CLI 及支持 `start_interval` 和 `up --wait` 的 Compose。仅受信执行进程挂载引擎套接字。引擎权限等同宿主管理员权限，请隔离运行主机。现场先按离线介质清单核验并导入全部镜像。安装目录只需 `compose.yaml` 和 `configure.sh`。以下为 AMD64 本地入口示例。

```sh
sh configure.sh amd64
docker compose -p aet up -d --pull never --wait
curl -fsS http://127.0.0.1:8080/aet/readyz
```

首次运行时 `init` 先校验模型目标和存储桶，再应用数据库迁移与分权规则。初始化成功后退出。重新运行沿用 .env 中的池和槽编号，并保留已有队列策略。通过可信渠道把 `secrets/setup_key` 交给首次设置人。在 `/aet/` 设置所有者邮箱与密码。完成后相同密钥不能再次建站。

不要把安装目录中的 .env、secrets 或数据库卷复制到公开位置。备份时配对保留配置、全部密钥、数据库和对象存储。主密钥用于解密已保存的凭据，丢失后重新生成无法恢复原凭据。

## 入口和模型

默认仅监听回环地址。修改 .env 中的 `AET_BIND` 和 `AET_PORT` 调整监听位置。供他人访问时在内网入口终止 TLS，原样转发 `/aet/` 路径和 Host 头，将 `AET_SCHEME=https` 写入 .env，限制上游仅允许可信代理访问。网页和 API 同源，长连接不缓冲，代理读取超时为 210 秒。外层代理也需关闭缓冲并保留读取时间。

管理员把内网模型的 CA 证书放入 `secrets/ca.pem`，然后修改 .env。按实际网段和证书域名替换下列示例。

```dotenv
AET_MODEL_TARGETS='[{"id":"internal","label":"内网模型","base":"https://models.example.test/v1","networks":["10.1.0.0/16"],"ca_file":"/run/secrets/ca.pem"}]'
```

重新执行启动命令。通过模型接入中心录入凭据、验证和发布。不要把令牌写入模型目标列表。MCP 使用 `AET_MCP_TARGETS`，作业回调配置放在 `secrets/callbacks`。替换证书或密钥文件后按维护窗口重建受影响的服务，确认重新挂载了新文件。

## 执行池和运维

默认新空间固定路由到 `AET_POOL`，队列容量 100，并发上限 4。每个 worker 只运行一个槽。第二个池使用单独的 UUID。先启动它，再将目标空间切换过去。以下命令在部署目录执行，空间号 3 仅为示例。变更前记录原池编号和操作者。切换前排空相关任务。

```sh
docker compose -p aet --profile secondary up -d --pull never --wait
second=$(sed -n 's/^AET_SECOND_POOL=//p' .env)
docker compose -p aet exec -T postgres psql -U aet -d aet -v ON_ERROR_STOP=1 -v pool="$second" <<'SQL'
UPDATE queue_policy SET pool_id=:'pool'::uuid WHERE workspace_id=3 AND isolation='sandbox'
  AND EXISTS (SELECT 1 FROM deployment_slots WHERE pool_id=:'pool'::uuid)
RETURNING workspace_id,pool_id;
SQL
```

更新行数必须为 1。检查公共空间侧栏的 **运行状态**，核对池号前八位和可用槽。停用工作进程前先确认没有空间仍指定该池。使用第二个池期间，后续 Compose 命令也带上 `--profile secondary`。

- `GET /aet/healthz` 只检查控制面存活。`GET /aet/readyz` 检查执行资源、对象存储和准入。执行受限返回 503。保留查询、重放和取消入口。
- `GET /aet/api/v1/operations` 仅允许公共空间内的组织所有者和管理员登录会话。快照包含各空间排队、租约、待接管任务和兼容槽。模型用量和错误按近 24 小时统计。作业的最近受理、观察和可信完成时间分别汇总。
- `AET_SLOW_MS` 默认为 15000。调低阈值可筛查慢请求，不改变模型调用超时。内网模型网关超时为 75 秒。默认团队预算与实际请求绑定的预算分开展示。
- `AET_TRACE=1` 开启本地请求追踪。日志仅记录请求号、路由模板、状态码和耗时。默认关闭。使用 `docker compose -p aet logs api scheduler worker` 排查，不导出请求正文、安装密钥、凭据或内部推理。
