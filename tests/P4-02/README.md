# 个人 MCP 连接验收

合并新版能力包界面后，复跑 [preview.py](preview.py) 时先点“返回修改”再重复预览，计时到工具复选框可操作且已选中。下方是旧界面记录。

## 主线已有交互

[原始样本](baseline.jsonl)对应主线 `5bb2047336cc419e4317441ebc3baae6374d3cff`。在 Windows 上用 Python 3.12.10、PostgreSQL 15.20、迁移 0066 和 Chromium 161.0.8219.4 运行。测试账号、数据库和 MCP 服务均为本次临时创建。Vite 使用生产构建。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:OPENBLAS_NUM_THREADS = '1'
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd ci --offline --prefix web
npm.cmd --offline --prefix web run build
python tests/P4-02/preview.py
```

[脚本](preview.py)由一名普通成员在个人能力包输入本机 MCP 地址，串行点击六次预览。浏览器从点击事件开始计时，直到工具复选框已选中且预览按钮可用。每次检查 HTTP 200、返回工具名 `lookup`、页面选中状态和对端请求序列。

首次 58 ms。重开五次中位数 34.6 ms，范围 33.6 到 55.7 ms。对端共收到六次初始化、六次初始化完成通知、六次工具列表读取，业务请求为零。候选版用同一路径复测。若中位数超过 41.52 ms，按开发计划排除负载差异再比较。

主线没有个人外部专家连接和空间智能体接入中心。连接检测含凭据、身份、能力和草稿校验，这项交互无基线。个人能力包数据只用于已有路径的回归比较。

## 候选版验证

后端 `85d714c`、页面和字段差异 `f24de31`，临时应用主代理的路由注册、工作台入口和超时配置。数据库迁移到 0069，API 连接使用 `aet_identity`，任务使用 `aet_tasks`。按上面的命令构建页面，保留环境变量并执行下列命令。

```powershell
python -m pytest -q tests/P4-02
python tests/P4-02/verify.py
python tests/P4-02/browser.py
python tests/P4-02/preview.py
```

- [能力和试跑反例](test_catalog.py)共 11 项通过。检查工具存在性、生命周期声明、未授权参数及操作号来源。
- [服务端实测](verify.jsonl)来自 [verify.py](verify.py)。使用独立进程的内网测试仓和临时私有 CA，未调用模型。使用同一消息键试跑两次，对端只收到一次 `stock_agent`，输入仅 `date=2026-12-01`，结果数量 12。带业务写入的试跑返回 403。该入口只允许已配置的只读查询。
- [浏览器实测](browser.jsonl)来自 [browser.py](browser.py)。Chromium 161.0.8219.4 普通成员页面，单用户、单连接、一个工具，每次从点击只读检测到工具名及完成提示同时出现。首次 133.8 ms，随后五次中位数 134.4 ms，范围 134 至 135.8 ms。每次 HTTP 200，逐次确认初始化、初始化完成通知、工具列表各一次，业务调用为零。
- [原个人能力包复测](candidate.jsonl)首次 54.4 ms，随后五次中位数 38.6 ms，范围 29.1 至 51 ms。六次业务调用为零。中位数未超复查线，样本范围重叠，不据此推断速度变化。

## X33 操作与反例

下表列出验收依据。X33-01 至 04 已在独立环境执行。X33-05 已核对无历史副本删除、试跑或发布历史阻止删除，以及同一主体删除空会话 204 后版本仍可读。含外部专家调用的会话、绑定引用及 X33-06 需随 P4-07、P4-10 和 P4-09 联测。

现场复核了[桌面](catalog-1280.png)、[窄屏](catalog-390.png)、[参数增加 site 后提示差异](changes.png)、[重复连接与空凭据副本](copy.png)和[仅提交不可核实](submit.png)。

| 编号 | 操作和反例 | 验收依据 |
|---|---|---|
| X33-01 | 普通成员保存个人连接，再复制和创建同端点连接 | 提示重复。列表、详情和副本不泄露密钥。他人拿到编号仍不可读写 |
| X33-02 | 反复只读检测，远端增删工具或修改参数、结果类型 | 检测的业务调用为零。显示清单、差异和不可核实的限制。旧报告不得发布 |
| X33-03 | 分别改地址、证书、凭据、超时和能力。用过期草稿提交 | 重检前阻止发布。错误能力不能发布。旧修订返回 412，已发布版本不变 |
| X33-04 | 试跑只读查询，发布多个版本，恢复历史版本 | 查询只调用一次，核对参数与结果。恢复产生新草稿，原发布版不变 |
| X33-05 | 删除未使用副本、有历史连接、被定义引用的连接和相关会话 | 可删除未使用副本。删除有历史或引用的连接返回 409。会话独立可删 |
| X33-06 | 在个人编辑器绑定能力，直接使用与主管委派 | 与 P4-07、P4-10、P4-09 联测，按调用身份、版本和对端记录核对 |

## 测试环境接入

从工程根目录将 `tests/P4-02` 和 `tests/e2e/external` 加入测试脚本的模块搜索路径。[connections.py](connections.py) 提供 `targets` 和 `publish`。调用方保管临时库的 `AET_MASTER_KEY`，在同一轮 API、执行器与重启间使用同一值。测试脚本仅生成本轮临时凭据。

```python
from connections import publish, targets
from warehouse import warehouse

with warehouse("query") as peer, targets(peer) as env:
    ref = publish(api, peer, name="乙仓", mode="query")
```

这里的 `api` 是已登录的 `lab.client`。若复用 P1-22 测试环境，在它配置完原端点后进入 `targets`。多个测试服务同时传给 `targets(*peers)`。测试服务和 API 在不同进程运行时，先进入 `targets`，再启动 API 与执行器。子进程默认继承测试环境，显式指定环境时将 `env` 合入本轮测试配置。已运行的独立进程不会自动获取新端点。该帮助函数只设置回环端点清单 `AET_MCP_ENDPOINTS`。真实 HTTPS 部署的证书和网络策略见[凭据命令](../../ops/credentials/README.md)。

`publish` 返回含来源、资源号、版本、工具名和工具指纹的 `ConnectionRef` 字典。测试作业声明时，给 `warehouse` 和 `publish` 同时传 `jobs` 或 `submit`。前者绑定核实、读取、停止，后者仅声明提交。两者只允许业务字段 `quantity`，操作号交由平台注入。
