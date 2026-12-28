# X28 交付结果与补件另开

[脱敏记录](proof.jsonl)使用 Chromium 161、独立 API 进程、临时 PostgreSQL 与 RustFS。主管和专家通过回环 HTTP 模型执行，测试沿用 P3-06 进程内 AgentScope 执行器和 [X28-01 文件场景](../inherit/scenario10.py)的临时沙箱句柄。没有连接公网服务。

## 浏览器现场

| 操作 | 实测结果 |
| --- | --- |
| [没有可用成果](failed.png) | 两个必需分工均无成果时显示失败。逐项列明缺口和下一步。没有来源、完成提示或安全重试。 |
| [盘点日不一致](conditions.png) | 两个分工分别报告周一、周二。保留两个来源，提示先确认共同条件，没有发布综合结论。 |
| [甲失败、乙成功](partial.png) | 甲调用未获授权的工具后失败，乙留下第 1 版文件。目标部分完成，页面只展示乙的成果。 |
| [打开乙的原版](version.png) | 在交付后另行发布第 2 版。页面仍定位原尝试的第 1 版，下载内容与原文逐字相同。 |
| [补件另开](select.png) | 390 像素宽度选择乙的成果和文件。上传甲仓补件，填写甲仓 5 箱。发出后按同键重投，只创建一个新根。 |
| [完整交付](complete.png) | 新目标仅派出甲一个子任务，主管答复合计 12 箱。页面逐一打开甲、乙及主管答复，仍能下载乙的第 1 版。原目标和历史均为部分完成。 |

另用 P2-06 浏览器故障用例核对技术重试。建连前失败可在原修订和版本重试，尝试从 1 增到 2，剩余额度从 3 降到 2。发出后断流、明确拒绝、原版停用均没有重试按钮。固定版本单测拒绝根、任务、尝试、修订、成果、成果版本和文件版本七种错配，并过滤非交付文件版本。

## 交互耗时

同一浏览器中分别加载 P3-10 前置版本 a036022 与本次生产构建，使用同一后端、同一部分目标和同一乙仓成果。旧版点“成果与来源”，新版点乙仓的“查看所引成果”。用页面时钟测量点击到详情标题渲染，再核对事件号和版本。交替运行，共同预热一次，保留五组样本。

旧版中位数为 268.2 毫秒，范围 223.8 至 351.3 毫秒。本次中位数为 290.1 毫秒，范围 229.9 至 324.2 毫秒，约为前置版本的 1.08 倍。补件另开从点击发送经范围确认到新问题可见，一次观测为 2140.5 毫秒。入箱、合批及执行器调度由服务端用例另测。

## 本地复跑

使用已有项目 Python 环境、Playwright Chromium、Docker 及预置镜像。Web 依赖需已安装，基线构建使用本机 npm 缓存。故障用例的运行名每次换新。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force .runtime/P3-10/base | Out-Null
git archive a036022 web/src web/index.html web/package.json web/package-lock.json web/vite.config.js --output=.runtime/P3-10/web.tar
tar -xf .runtime/P3-10/web.tar -C .runtime/P3-10/base
npm --prefix .runtime/P3-10/base/web ci --offline --no-audit --no-fund
npm --prefix .runtime/P3-10/base/web run build
npm --prefix web run build
node tests/P3-10/web/sources.mjs
python tests/P3-10/web/compare10.py
python tests/P3-10/web/reopen10.py
python tests/P2-06/web/failures.py p310-faults
```
