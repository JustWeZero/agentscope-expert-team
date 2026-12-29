# P6-01 · X49 离线 API 交付复测

2026-12-29，在 `da361aa` 上叠加本目录、`contracts/export/`、`examples/` 和 `docs/api/`。迁移至 0089。环境为 Windows x64、Python 3.12.10、Node.js 22.19.0、Git Bash 5.2.37、cURL 8.11.0、Playwright Chromium 161.0.8219.4。Docker 预置项目固定的 PostgreSQL 15、RustFS 和 nginx 镜像，本次 nginx 镜像 ID 前缀为 `d7651a0bea49`。

参考 CubePlex `adc5a9de0..ccf8a6da2` 的 API 模板及 `frontend/packages/web/__tests__/e2e/api-docs.spec.ts`，核对离线资源、指南、交互参考和示例。对照 CubeLoop `763f009cc..b7f9e6ef0` 的 `tests/checkpointer/test_host_wait.py` 核对恢复边界。本地手册仅预览请求路径，真实写请求由命令行示例发起。

## 本地复跑

在仓库根目录启用项目环境，设置 `BASH` 指向可用的 Bash。Windows 使用 Git Bash。Docker Desktop 须能从容器经 `host.docker.internal` 访问本机回环服务。测试使用临时角色和容器，退出后清理。Python 断言须保持启用。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = "1"
$env:BASH = "C:/work/Git/bin/bash.exe"
$out = ".runtime/p6/api"
python -m contracts.export --prefix /aet --out "$out/site"
python -m pytest -q tests/P6-01
python tests/P6-01/browser.py "$out/site"
python tests/P6-01/onsite.py
python tests/P6-01/access.py
python tests/P3-10/inherit/reopen.py
python tests/P3-10/inherit/transitive.py
python tests/P3-10/inherit/verify_pending.py
python tests/P3-09/operations/api.py
python tests/P6-01/faults.py
python tests/P6-01/retrieval.py
python -m pytest -q tests/P5/test_callback_results.py
```

复测按下表顺序核对输出。原始日志在工作树 `.runtime/p6/api/` 下，仅供本地查验。三端共用实际 FastAPI、nginx、队列、数据库、对象存储和 AgentScope 执行流程。回环 HTTP 模型按步骤提供确定的指令，MCP 账本在独立进程中记录调用。此处仅验 API 交付，不代表麒麟实装或客户内网模型联验。

| 子用例 | 操作与实测结果 | 本地证据 |
|---|---|---|
| X49-01 | [路由与模式](test_export.py)逐一核对注册方法、路径、请求、响应状态及模式引用。7 项通过。基线应用导出 182 个路径、209 个操作。新增部署路由时按实际注册数量复核 | pytest.log、site/openapi.json |
| X49-02 | [断网首开](browser.py)五次，每次新进程和新配置。参数替换、无结果检索、模式展开、下载 OpenAPI 和全部示例均通过。每次仅加载本地 HTML，外部请求 0 次 | browser.log、browser.zip、guide.png、reference.png、phone.png |
| X49-03 / X09 / X29 | [普通成员通过代理](onsite.py)用 Python、Node.js、cURL 分别发起新任务，同键再发各只得到一个根。三端分别从 1 续到 2、38 续到 39、75 续到 76。与事件分页的下一条一致。错误 wait_version 返回 409，按原问题回复后仅对应尝试恢复 | onsite.log |
| X49-04 / X28 | 同上。甲仓答复后成功，乙仓调用越权工具失败。三个根均为 partial，failed 为 false，存在缺口、成功来源、两个子任务和可读的固定版本正文。业务工具写入 0 次。另一账号查任务均返回 404 | onsite.log |
| X49-05 | [三个中心](access.py)由公共空间管理员发布。成员查目录、详情及外发预览，未见管理草稿、报告、内部指令或凭据字段。外发预览的 endpoint 与授权接收方一致。成员管理请求返回 403。同步试跑返回 result，异步 once 仅返回收据，执行后快照 done。两条路径各查仓库 1 次 | access.log |
| X28-01 | [补件](../P3-10/inherit/reopen.py)并发同键和重放共 3 次，仅建 1 个目标。改版本 409，跨账号或跨树 404。旧版读取 1 次，只补做甲仓，2 个来源可打开。失权后不再暴露引用，[上游撤权](../P3-10/inherit/transitive.py)后拒绝 409 且模型调用 0 次。[遇未决写入](../P3-10/inherit/verify_pending.py)只查原号 1 次，新增提交 0 次 | reopen.log、transitive.log、verify_pending.log |
| G02-01 | [故障](faults.py)在发送标记后终止、入账后断流、连续两次原号查询 404，入账分别为 0、1、0 笔。恢复后均未知，停止跟踪无重发。[API](../P3-09/operations/api.py)拒绝伪造状态 422，换用户 404 | g02.log、api.log |
| G02-02 | 查看时 1 笔，删除时 2 笔。核实记录依次为 2、1、0，迟到回执未重建会话，删除后原入口 404 | g02.log、api.log |
| X44-01 | [原作业取回](retrieval.py)在真实受理后注入可分页的成功结果。该操作只入账 1 次。旧凭据失效 409，非授权人 403，错误主体、伪造归属各 409，端点移出准入名单 403，原主体授权 204。原绑定不变，其他读者 404。本人读两页后撤权，缓存和下页均 409。另跑 [P5 结果生命周期](../P5/test_callback_results.py) 1 项通过 | retrieval.log、x44.log |

旧 P3-09 故障脚本在 P5 引入 external_job 后以调度角色执行恢复，缺少该表读取权限。这里复用原断言，按当前执行进程使用 `db/runner_grants.sql` 创建临时 aet_runner，未放宽调度角色权限。

## 首开与审阅

主线 `da361aa` 无可比离线页面。取导航开始至 DOM 初始化和首次内容绘制两者中较晚的时点，不含启动浏览器。单页 272309 字节，并发 1，本次样本为 124、88、80、96、96 毫秒，中位 96 毫秒。文件读取完成时间为 3.9 至 6.0 毫秒，DOM 初始化为 69.9 至 108.8 毫秒。主要耗时在文档解析、脚本初始化和首帧渲染。保留首组样本作为后续比较依据。

直接打开 `.runtime/p6/api/site/index.html`，按[接入说明](../../docs/api/README.md)搜索流式接口、填入 42，确认路径为 `/aet/api/v1/tasks/42/stream`。可在「客户端示例」核对脚本，结合 onsite.log 的 X49-client 和 nginx 请求记录检查实际结果。
