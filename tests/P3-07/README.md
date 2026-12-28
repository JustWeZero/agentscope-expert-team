# X29 定向回复与停止范围

[脱敏实测](proof.jsonl)使用隔离的 PostgreSQL、RustFS、回环 HTTP 模型、真实队列和 AgentScope 2.0.13。执行器沿用 P2-04 的进程内 guest。外部写入的未知状态由测试装入临时账本，未连接线上服务。

## 从首页找回问题

1. 双仓主管委派两名专家，各执行一次 ask_user。关闭第一个浏览器和独立 API 进程，再启动新进程和新 Chromium。先登录个人空间，待答为空。从首页切回公共空间，[两题按专家与任务区分](screens/inbox.png)。
2. 从列表点乙仓，输入框自动聚焦。[仅追加指令](screens/guide.png)后仍有两题。先答乙仓再答甲仓，只有乙仓的后续推理包含指令。每题原尝试各恢复一次。[主管汇总](screens/done.png)后待办归零。
3. 同题不同键并发回复只得到一次成功，另一次返回 409。同键重投复用收据。错误修订、问题版本、任务或尝试不能代答，其他所有者不可答。伪装为工具通知的回复被拒，排队追问不改变原问题。

## 逐级停止

在任务图先仅停主管尝试，再[取消甲仓分支](screens/branch.png)。问题关闭，未消费指令作废，等待其完成的场外任务失败。独立乙仓正常完成。最后停止全部，原失败事件仅一条，[最终状态](screens/graph.png)保留完成和失败记录。另验两级分支停止、只停主管后最后一个子任务完成时根自动取消。

分别在模型返回最终文本和未开始工具前停止，工具启动、提交最终答案、残留活动槽均为零。模拟已发送但回执缺失的操作，停止后保留原查询号。两次核实仅查询一次，根仍取消。测试初始版本的 guest 在停止时出现退出告警，主集成分支 c6cb071 已单独修复。

## 交互计时

从点击确认停止到浏览器收到响应并查库确认已取消，停止本次、取消分支、停止全部分别为 226.53、275.06、197.54 毫秒。两次反序答复从触发按钮到对应表单消失分别为 451.97、446.83 毫秒。上述各动作只有一次观测。

主线 d6bb697 无待答入口。比较使用 P3-07 前置集成版本 2f7398f 和本次 Web 构建，共用同一后端、待答任务与 Chromium 版本。交替测量打开列表后从点击原问题到答复框聚焦，预热一次，计五次。这里仅比较共同支持的单题操作。

前置版本中位数为 474.9 毫秒，本次为 512 毫秒。两组范围分别为 444.3 至 540.3 毫秒、411.4 至 532.5 毫秒。样本少且波动较大，不据此推断加速。

另对四个真实待答任务分别执行取消、修改目标、删除对话、撤销公共空间成员资格。浏览器重新获得焦点后，原列表的数量、摘要、按钮均消失。前两项的迟答为 409，删除后为 404。撤权后客户端回到个人空间，待答列表为空，原任务接口拒绝访问。

## 本地复跑

使用项目 Python 环境、Docker、预置镜像、Playwright Chromium 和已安装的 Web 依赖。临时服务自行选取回环端口。保留断言。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force .runtime/P3-07/base | Out-Null
git archive 2f7398f web/src web/index.html web/package.json web/package-lock.json web/vite.config.js --output=.runtime/P3-07/base.tar
tar -xf .runtime/P3-07/base.tar -C .runtime/P3-07/base
npm --prefix .runtime/P3-07/base/web ci --offline --no-fund --no-audit
npm --prefix .runtime/P3-07/base/web run build
npm --prefix web run build
node tests/P1-23/questions.mjs
python tests/P2-11/server/branches.py
python tests/P3-07/controls07.py
python tests/P3-07/browser07.py
python tests/P3-07/graph07.py
python tests/P3-07/scope07.py
```
