# 从正式页面与简答专家对话

适用于本机 Windows x64、PowerShell 7.2 以上、WSL 和 Docker Desktop Linux 引擎。用独立空库、对象桶、账号、执行池及端口演示。同一对话可连续追问。退出后清理这次服务与实验数据，重开验证请在退出前完成。

## 本地真实模型

在工程根目录的 Git 忽略文件 `.env` 中设置 `AET_DEEPSEEK_KEY_FILE`，值为密钥文本文件的绝对路径。进程环境中的同名设置优先。开发启动器只读取该路径，使用 [DeepSeek 官方 API](https://api-docs.deepseek.com/zh-cn/) 的 `deepseek-flash` 和 Chat Completions。密钥不可读或无效时终止，不自动更换供应商。模型管理服务单独加载环境时，使用以下接入目标。

```dotenv
AET_MODEL_TARGETS='[{"id":"deepseek","base":"https://api.deepseek.com","label":"DeepSeek"}]'
```

配置后完成下方第 1 步即可运行 `pwsh -NoProfile -File deploy/dev/start.ps1`，无需拉取 vLLM 镜像或加载 GPU 权重。控制台显示当前模式。真实会话、摘要、工具回填、主管和专家会把输入发送至官方 API 并产生用量。只使用获准外发的内容。本地验证脚本的 `-VerifyModels`、`-VerifySpaceModels`、`-VerifyPresets`、`-VerifyDispatch`、`-VerifyTeam` 复用同一选择。个人模型和空间模型仍各自校验凭据及版本，不能借用预置专家的凭据。受控测试保持隔离。

## 准备

1. 在仓库根目录执行 `uv sync --frozen` 和 `npm ci --prefix web`。确认 [PostgreSQL 与 RustFS 镜像](../../tests/P1-12/README.md)已经备齐，按[离线镜像说明](../../deploy/runner/README.md)构建 Linux AMD64 AgentScope 镜像。确保 `deploy/runner/offline/runner-amd64.id` 对应本机实际镜像。
2. 仅未配置 DeepSeek 时需要第 2、3 步。Windows Docker 上下文须为 desktop-linux，默认 WSL 发行版中的 Docker CLI 须连接同一引擎。运行 `wsl.exe -- nvidia-smi` 确认 GPU 可用。模型目录为 WSL 的 `/home/lzj/work/models/Qwen3.5-9B`。脚本只读挂载该目录，不下载或改写权重。
3. 启动脚本使用 Docker Hub 的 `vllm/vllm-openai:latest` 在本轮解析出的 AMD64 镜像。若未缓存，按本次清单摘要获取。脚本核对镜像内容 ID，标签变化时不会自行改用其他版本。

```powershell
docker pull --platform linux/amd64 vllm/vllm-openai@sha256:c2e25b009b8319d13555ef770547208444d6d5d8ab6eed6ef407871863a32ec1
pwsh -NoProfile -File deploy/dev/start.ps1
```

## 操作

- DeepSeek 模式先校验官方模型列表。离线模式等待 vLLM 加载。脚本生成仅本次使用的随机 API Key，文件只授予当前 Windows 账号访问权限。模型只映射到 127.0.0.1 的随机端口。服务端先验证匿名访问模型列表返回 401，授权访问能找到 Qwen3.5-9B。
- 在终端为本轮设置登录密码，使用 8 至 128 位英文字母和数字，两种都要有。打开终端打印的回环页面，用 `owner@example.test` 登录。在公共空间选择“简答专家”。页面使用 [web/src](../../web/src/) 的生产构建。
- 发送“请用两句话介绍杭州西湖的位置和风景。”查看增量和最终答复。刷新，关闭标签页，再通过同一浏览器的原链接或最近对话重开。用“新对话”发送较长的问题，在生成中点击“取消生成”。刷新后应仍显示已取消。
- 在同一对话追问，模型会收到前面已完成的问答。右上角的“新对话”和侧栏同名按钮均可清空上下文。已取消、失败的提问只显示在记录中。每次完成后显示请求时长、输入与输出 Token 数及平均每个输出 Token 的用时。
- 输入框底部可选思考强度。离线 Qwen 默认关闭，低、中、高的思考预算分别为 64、192、384 Token。开启思考时可能需要多等几秒才看到正文。
- 选择低、中或高并发送消息。模型返回思考文本后，页面自动展开「正在思考…」并逐段显示。正文开始时自动收起，点击「思考过程」可再次展开。重开已完成的对话也能查看。模型未提供思考文本时不显示该区域。后续追问和压缩不会带上思考文本。
- 在“最近对话”中点击标题右侧的“…”可重命名或删除。删除需确认，会停止当前任务并移除整段历史，无法恢复。
- 输入框上方显示上下文占用、窗口上限、占比和已累计的 Token。占用取最近成功答复的输入与输出之和，累计包括摘要生成。续问前会重新计算实际输入长度，达到窗口 70% 时自动用同一模型压缩历史。摘要可能丢失细节，原文仍可滚动查看。
- 确认任务已经停止后，在终端按回车，等待退出。保留缓存镜像和独立构建目录。意外中断时，按本轮输出的容器 ID、`aet.qwen`、`aet.p112` 和 `aet.pool` 核对归属，再按[执行池回收说明](../../deploy/runner/README.md)处理。不要清理整个引擎。

## 边界与排错

[开发入口](../../deploy/dev/first_run.py)复用[隔离实验夹具](../../tests/P1-13/lab13.py)新建服务和账号，执行端使用 [app.runner.serve](../../app/runner/__init__.py)。仅用于本机开发。正式部署需独立的受保护身份、数据库、对象服务与配置。依次[应用全部迁移](../design/database.md#升级与回退)，再为独立账号安装 identity、task、scheduler、checkpoint、model 和 runner 授权。aet_runner 继承调度角色并另获输入、摘要和结果权限。模型管理端按权限接收新凭据并立即密封，任务输入不携带模型密钥或执行池注册密钥。默认入口没有绑定工具。仅在独立实验环境按 [P1-15b 复现说明](../../tests/P1-15/b/README.md)创建带合成记录的预置测试版。

未发布专家应检查工作空间与分发。503 应检查 AgentScope 镜像和槽的实测就绪状态。存储不可达时阻止调用。模型拒绝或返回不完整时按[网关契约](../../contracts/models/README.md)核对配置和账本。结果未知时请核对原请求号，避免重复发送。模型会话窗口按本机显存限制，过长的输入可能由服务拒绝。本机上下文上限为 2,048 Token，包含历史、问题、思考和输出。超出时可新建对话。

## P1 集成复跑

以下命令使用临时库。切勿把测试连接替换成业务库。先在仓库根目录用已准备好的离线依赖构建页面。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $PWD.Path
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
$run = 'verify-' + [guid]::NewGuid().ToString('N').Substring(0,12)
.venv/Scripts/python.exe -B tests/e2e/p1/first.py $run
pwsh -NoProfile -File deploy/dev/start.ps1 -VerifyDispatch
```

第一条 Python 命令启动受控模型。最后一条使用本机配置的真实模型。脚本自动建库、初始化所有者、签发邀请、注册成员、重新登录，再由部署端授予该成员固定版本的验证专家。检查一笔真实答复、重读、另一账号拒绝、取消和重放。另发布两个同名空间版本，在两代租约之间停用第 1 版，检查第 2 版不会接手调用。结果在 `tests/e2e/p1/.runtime`，最后一条应为 `PASS`。此驱动使用内存对象存储。真实对象存储恢复和并发执行端见 [P1 联测](../../tests/e2e/p1/)。

### 定位请求失败

| 现象 | 经办人和处理 |
|---|---|
| 登录成功却看不到专家或模型 | 成员先确认当前空间。个人模型只在本人的个人空间可用。空间管理员核对成员资格、是否归档、授权发布版本和停用记录。 |
| 绑定错误或原版本已停用 | 资源维护者检查专家、模型及工具的发布版本、指纹和引用。重新验证并选择可用版本。旧任务不自动切换到同名模型。 |
| 拒绝访问或证书错误 | 部署方提供内网模型、凭据、私有 CA、精确主机和端口及允许网段。检查所有解析地址、证书主机名和窗口大小。密钥由凭据代理管理，排查记录仅留请求号。 |
| 409、429 或 503 | 运维先核对具体错误码。准入关闭查全局和空间开关，队满查配额、等待时间，执行池不可用查心跳、版本、隔离类型、池和真实专家槽。恢复后先按原幂等键重读收据，避免重复提交。 |
| 模型或工具调用状态未知 | 运维按请求号、调用号和清单对照模型网关与工具端。取消先阻止后续派发，已送达的操作仍须按原回执核实。 |

部署调度角色可查询 `scheduler_queue_status` 的空间策略、健康槽和最老队龄。用 `scheduler_dispatch_timing` 按任务、尝试和租约代次对照传送、领取和启动时刻。只在新的独立库完成演练。
