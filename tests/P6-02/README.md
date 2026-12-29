# P6-02 生产部署和观测复验

仅在专用 Docker 引擎上运行。脚本创建独立 Compose 项目和新卷。不得指定生产目录。需要项目的 Python 3.12 开发依赖、Playwright Chromium、Docker 及五个已导入的同架构镜像。构建步骤见[部署说明](../../deploy/compose/README.md)。从仓库根目录执行下列命令。

```sh
export P602_RUN=compose-verify
export AET_ARCH=amd64
export AET_VERSION=p6.0
export AET_PORT=18062
python -m pytest -q tests/P6-02
python tests/P6-02/startup.py
python tests/P6-02/lab.py
python tests/P6-02/onsite.py
```

更换架构时一并设置 `AET_ARCH=arm64`、`AET_VERSION=p6.0-arm64`。再次从空库复验时使用新的运行名和端口。不要让宿主的同名环境变量覆盖 .env。

1. X52-01 核对 `startup.jsonl`。脚本核验重复生成配置不改变安装密钥、无镜像拉取策略例外、外部仅暴露 Web、只有执行进程挂载 Docker。第一次空库初始化单列。预热后重复 5 轮，每轮先执行 `down` 保留卷。计时从新一次 `up` 调用起，到 Compose 报告健康、反代就绪和首次设置接口返回正确结果为止。构建和导入不在计时内。
2. X52-02 在 `/aet/` 使用公共空间的组织所有者和管理员账号打开 **运行状态**，点击 **刷新**。核对两个在线池、路由、租约、积压、慢请求和预算。成员看不到入口，直接查询返回 403。首次设置重复提交返回 409。
3. X10-01 用私有 CA 和隔离 HTTPS 对端完成模型验证及发布。成员绑定后提交任务。使用实际 Sandbox，确认只产生一条尝试、传送、领取和启动，业务对端接到一次请求。模型数据由[受控服务](model.py)生成，验证阶段的两次请求单独计数。该场景不测模型质量。
4. X10-02 停止固定的主池。备用池仍在线，页面显示缺少兼容槽，存活探针为 200，就绪探针为 503。同键请求返回原收据，查询仍可读取答复。新请求返回 503。比对 `attempt`、`scheduler_dispatch_timing` 和对端调用次数，新增数必须为 0。重新启用原池后就绪探针恢复为 200。
5. X52-03 检查调用日志和运维 JSON 不含已注入的安装密钥、模型凭据、密码、请求正文和内部推理标记。X30 与 X47 在此核对默认预算、等待和作业时间字段。预算消耗与可信完成的业务状态转换另见 P3、P5 验收。

结果在 `.runtime/p6/$P602_RUN/`。可归档 `startup.jsonl`、`acceptance.json` 和截图。不要复制 `site/`，其中包含临时账号、证书和密钥。测试结束后保留环境以便审阅。仅检查现有环境时打开 `http://127.0.0.1:18062/aet/`，从受限的 `site/accounts` 读取测试账号。先用 owner 查看，再用 member 验证入口隐藏。停止时读取 `site/project` 中的项目名，先停止名为该项目名加 `-model` 的测试容器，再在 site 下用同一项目名和 `--profile secondary` 停止 Compose 服务。
