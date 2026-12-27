# AgentScope 专家团队

当前可在 PostgreSQL 上运行[首次设置、本地登录和空间选择](tests/P1-07/README.md)。[任务 API](docs/design/api.md#任务契约-v1) 支持提交、查收据、取快照、按游标读事件和取消。[P1-08](tests/P1-08/README.md) 记录固定版本的受理流程。[P1-09 隔离验证](tests/P1-09/README.md) 可启动独立调度服务与两个执行进程，复现竞争领取、过期接管、取消及限流。只运行执行资格探针，尚未接入真实专家推理。

1. [需求规格](01-Requirements.md) 说明用户怎样直接使用专家或通过主管组织协作。
2. [系统设计](02-Design.md) 定义任务模型、调度、权限、故障恢复和通用接入方案。
3. [验收清单](03-Parity.md) 列出交付条件和容易遗漏的反例。
4. [开发计划](04-Development-Plan.md) 记录各项依赖与验收状态。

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

## 保留的工程设置

- Python 项目与依赖锁保留在根目录。Vue 和 Vite 配置保留在 `web/`。安装依赖不会生成应用。
- 本地环境变量可存放在 Git 忽略的 `.env` 中。使用 `uv run --frozen --env-file .env` 显式加载，避免将数据库口令或安装密钥提交到仓库。
- [项目技能](.agents/skills/verify-worker-lease/SKILL.md) 原样保留。它依赖已移出的旧执行器与表结构，当前不能用作新架构的验收。
