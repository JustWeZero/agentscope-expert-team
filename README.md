# AgentScope 专家团队

P6 交付请先读 [Linux x86_64 离线部署手册](docs/runbooks/deploy-amd64.md)和[使用手册](docs/runbooks/user-guide.md)。两本手册按交付压缩包的目录编写。若直接使用独立的 `kylin-amd64` 介质目录，按[原始介质安装说明](docs/runbooks/install.md)校验，并用该目录替换手册中的 `/opt/aet-p6-amd64/media`。交互验收结果与尚待现场验证的项目见 [P6 验收记录](docs/verification/P6.md)。

[离线范围审核表](docs/research/offline-scope.md)记录当前交付范围和待审项。[P1-16](tests/P1-16/README.md) 实现本地注册与离线邀请码。新安装完成首次设置后默认允许自主建号，首次进入同一公共空间。升级保留已有策略。每人另有个人空间。

当前可在 PostgreSQL 上运行[首次设置、本地登录和空间选择](tests/P1-07/README.md)。[任务 API](docs/design/api.md#任务契约-v1) 支持提交、查收据、取快照、按游标读事件和取消。[P1-08](tests/P1-08/README.md) 记录固定版本的受理流程。[P1-09 隔离验证](tests/P1-09/README.md) 可启动独立调度服务与两个执行进程，复现竞争领取、过期接管、取消及限流。[P1-10 Sandbox](docs/design/sandbox.md) 增加独立执行池、受限 Shell、权限监测和故障回收。[单专家首次运行](docs/runbooks/first-run.md)说明如何从正式页面使用本地模型，查看流式进度、取消和重开。

1. [需求规格](01-Requirements.md) 说明用户怎样直接使用专家或通过主管组织协作。
2. [系统设计](02-Design.md) 定义任务模型、调度、权限、故障恢复和通用接入方案。
3. [验收清单](03-Parity.md) 列出交付条件和容易遗漏的反例。
4. [开发计划](04-Development-Plan.md) 记录各项依赖与验收状态。

[空间共享设计](02-Design.md#工作空间共享的三个中心)和[开发顺序](04-Development-Plan.md#空间共享中心的开发顺序)列出待建设的模型接入中心、智能体接入中心和智能体定义中心。成员可复用空间发布的能力，个人会话与文件保持独立。

[P1-15b](tests/P1-15/b/README.md) 已在隔离测试发布版中接通固定只读工具。专家能在同一任务中查询、按需压缩历史并续答。默认预置专家未授权工具，仍返回 `tool_denied`。[P1-15c](tests/P1-15/c/README.md) 已在新容器恢复原文件、查询与续答，通过本机 Qwen 和受控故障实验。详见[工具契约](contracts/tools/README.md)、[执行协议](docs/design/executor.md#同一任务内调用工具)和[分期安排](04-Development-Plan.md#原生专家的开发顺序)。

## 运行 P1-07

需要 Python 3.12、uv、Node.js 和专用 PostgreSQL 15+ 空库。若只需复现验收，使用[隔离运行器](tests/P1-07/README.md#复现)，无需手工配库。以下命令在仓库根目录运行。

1. 用迁移所有者的连接串设置进程环境变量 `DATABASE_URL`，运行 `uv run --frozen python -m app.storage.migrate`。确保 public 模式不允许非可信角色建对象。
2. 部署方创建专用登录角色 `aet_identity`，独立配置数据库口令。角色不能是表主、超级用户或有 BYPASSRLS。由迁移所有者在同一库执行 [db/identity_grants.sql](db/identity_grants.sql)。
3. 将 `DATABASE_URL` 换成该身份角色的连接串。用可信渠道把随机安装密钥注入服务端 `SETUP_KEY`，并交给首次设置人。不要写入 Vite 变量或源文件。未配置密钥时默认拒绝初始化。
4. 构建并启动同源页面与 API。

```powershell
npm --prefix web ci
npm --prefix web run build
uv run --frozen uvicorn app.api:app --host 127.0.0.1 --port 8000 --no-access-log
```

打开 [本机入口](http://127.0.0.1:8000/)，输入所有者邮箱和密码，按页面提示填写安装密钥。密码须为 8 至 128 位，只能使用英文字母和数字，至少各一个。完成后进入公共空间。选中个人空间并退出，重新登录会回到该空间。安装完成后可移除服务端安装密钥。部署边界、恢复指引和 API 请求见[身份接口设计](docs/design/api.md)。

## 运行 P1-10

[独立执行池部署](deploy/runner/README.md) 列出镜像摘要、架构检查和启动命令。调度端使用 [0005 迁移](db/migrations/0005_sandbox.sql) 和独立的 SANDBOX_KEY。实验空间须显式选择 sandbox。探针仅用于既有验证，不能代领 Sandbox 任务。无兼容健康端时新请求返回 503，保留查询、同键重放和取消。

[隔离复现](tests/P1-10/README.md) 从临时空库启动独立控制面、调度与执行进程。需预先缓存固定摘要的 Linux 镜像和本地 PostgreSQL 测试包。无需修改手动验证环境或加载 .env。两种架构分开运行。

```powershell
$env:P110_ARCH = 'amd64'
uv run --frozen python tests/P1-10/run.py
$env:P110_ARCH = 'arm64'
uv run --frozen python tests/P1-10/run.py
Remove-Item Env:P110_ARCH
```

P1-10 恢复实验只复制经过归属和摘要校验的工作文件。下列联合实验另测从正式对象存储读回并装入新环境。

## 验证 P1-11 和 P1-12

[模型契约](contracts/models/README.md)说明预置专家、固定连接和流式终态。[网关验收](tests/P1-11/README.md)分别记录 DeepSeek 官方请求、同名异源的受控服务和确定性配置。[检查点设计](docs/design/checkpoints.md)与[存储及流水验收](tests/P1-12/README.md)涵盖 PostgreSQL、私有 RustFS 桶、外部回执和各个中断点。两项共用[执行资格与停止规则](docs/design/executor.md)。两项可按服务接口独立调用。[P1-13](tests/P1-13/README.md)已接通真实 Agent 推理，变量授权留给 P1-21。

先按各自验收页准备运行时、固定镜像和依赖。以下命令只使用隔离服务和合成输入，最后一条仅离线核对既有真实请求。真实模式需要另外授权。新数据库按 [0006](db/migrations/0006_checkpoints.sql)、[0007](db/migrations/0007_models.sql) 顺序升级，并按[数据库设计](docs/design/database.md)配置分权，不要把手动验证库接入实验。

```powershell
uv run --frozen python tests/P1-11/run.py
uv run --frozen python tests/P1-12/run.py full
uv run --frozen python tests/P1-12/run.py performance
uv run --frozen python tests/P1-12/bridge.py
uv run --frozen python tests/P1-11/reconcile.py tests/P1-11/live.jsonl
```

## 保留的工程设置

- Python 项目与依赖锁保留在根目录。Vue 和 Vite 配置保留在 `web/`。安装依赖不会生成应用。
- 本地环境变量可存放在 Git 忽略的 `.env` 中。使用 `uv run --frozen --env-file .env` 显式加载，避免将数据库口令或安装密钥提交到仓库。
- [项目技能](.agents/skills/verify-worker-lease/SKILL.md) 原样保留。它依赖已移出的旧执行器与表结构，当前不能用作新架构的验收。
