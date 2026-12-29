# P6-04 首次安装引导联验

使用已预置的五个 Compose 镜像和项目测试环境。在仓库根目录执行。脚本复用 P6-02 的测试安装程序、临时 PostgreSQL 和 RustFS、双执行池及独立内网 TLS 模型，不接入既有实例。正式用户只需执行[首次安装引导](../../../docs/runbooks/onboarding.md)，无需本测试环境。

```powershell
$env:PYTHONUTF8 = "1"
$env:AET_VERSION = "p6.0"
$env:AET_PORT = "18564"
$env:AET_ONBOARDING_RUN = "onboarding-" + [guid]::NewGuid().ToString("N")
python tests/P6-04/onboarding/site_lab.py
python tests/P6-04/onboarding/scenario.py
```

用例从空库运行一次。在 `.runtime/p6/$env:AET_ONBOARDING_RUN/site` 下核对本次随机生成的 project 文件。该目录包括临时口令、私钥和测试配置，不得随日志分发。结束后按项目名移除测试模型容器和本次 Compose 项目，清理临时凭据。

## 2026-12-29 本地记录

Windows x64 Docker Desktop，Linux amd64 容器，迁移至 0090，7 个健康服务、2 个执行池。基线为 `da361aa` 加 P6 Compose 交付文件。使用 `aet/*:p6rc`，应用镜像 ID 前缀 `eef56e6ef02e`。本次候选镜像早于引导脚本，先通过 `docker compose cp` 将 `ops/onboarding/` 放入本次隔离 API 容器的 `/aet/ops/`。镜像中已包含该模块时省略此步骤。仅用 `docker compose exec -T api python -m ops.onboarding` 通过正式 API 设置账号和预置，无 SQL 建号、分发或任务注入。

| 场景 | 实测结果 |
|---|---|
| X51-01-A 安装管理员 | 空库创建所有者并验证安装专用模型。预置专家 v1 只发给公共空间。重复安装复用原授权与邀请，对端仍为 2 次探测。重复初始设置 409，重复兑换邀请码 403 |
| X51-01-B 受邀成员 | 个人 API 密钥 0 个。公共空间和个人空间直接绑定管理员模型各返回 409，个人空间猜测模型详情返回 404。成员只看到公共空间的 preset 目标。首问完成，重登后重开原答复没有增加模型调用 |
| X51-01-C 模型停用 | 管理命令指向模型管理员。重跑 install 不会恢复已停用模型，旧目标提交返回 409 release_revoked，新任务和模型请求均为 0。restore 重新探测 2 次，绑定新的模型 v2 和专家 v2，同一成员正常完成新任务 |
| X51-01-D 撤回授权 | 管理命令指向组织管理员。重跑 install 不会恢复已撤销授权，旧目标提交返回 409 release_revoked，新任务和模型请求均为 0。restore 重授同一版本，不重新探测，同一成员正常完成新任务 |
| X07 / G06 存储与计数 | 4 次验证请求、3 次正式请求。3 条 live 模型调用均由 binding_ref 关联到预置接收记录。根任务、任务、尝试、修订、事件、模型调用、绑定和预置引用中无原始模型凭据或邀请码 |

本次原始脱敏日志为 `.runtime/p6/onboarding-final/prepare.log` 与 `exercise.log`。受控对端按固定输入返回结果。此项只证明本地首次安装引导流程，麒麟双架构、现场模型和正式离线包验收另记。
