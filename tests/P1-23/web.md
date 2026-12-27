# X09 浏览器验收

[双页工具记录](tool_web.jsonl)中的两个 Chromium 页面分别打开任务流与会话流。使用 [dual 的受控模型](server/dual.py)，同一租约内 AgentScope 经本机 HTTP 请求 3 次，实际查询同名工具 2 次。两个页面各收到 15 条进度帧。[执行中](screenshots/active.png)未出现最终答复。逆序重复投递未增加卡片，缺口重读游标 16。两个页面断网关闭流，再从 16 续接，到游标 18 时各显示 [一条答复](screenshots/done.png)。追问后取消，迟到的内容未显示。删除后打开的订阅为 0，回收 RustFS 对象 10 个。这里使用线程客体，容器隔离另验。

[待答与删除记录](web.jsonl)使用两个独立登录上下文、真实服务和数据库预置的待答、未决操作。取快照与订阅之间插入问题，两页都能收到。刷新后从 [待补充信息](screenshots/inbox.png) 反序回答两个问题，同键取得原收据，每个问题仅恢复一次。[窄屏回复框](screenshots/waiting-narrow.png)保留原问题与进度。另一个账号查不到问题。[删除预览](screenshots/delete.png)显示 1 笔，复制值与已登记标识相等，确认前再加入无标识的一笔。删除后只保留 2 笔核实记录。旧链接、同键重放、补答及事件接口均返回 404。撤销登录后页面、草稿、收据和订阅清空。

## 最近对话耗时

[同服务交替测试](web_paired.jsonl)使用同一浏览器、服务、数据库、账号和任务，两个独立上下文分别加载 `cf0a872` 与当前构建。只替换旧页面的静态文件，两边使用正式 API。每个页面预热一次，再交替执行 5 次，从点击最近对话计至问题正文加入 DOM，中位数分别为 424.4 和 389.4 毫秒。样本区间重叠，不能据此推断提速。分时运行时波动明显，[基线](web_before.jsonl) 377.2、[首轮](web_after.jsonl) 159.1、[整合后](web_compared.jsonl) 1375.3 毫秒，均保留原始记录。

## 复跑

在仓库根目录执行。需要项目 Python 环境、Playwright Chromium、Docker 中已备好的 PostgreSQL 和 RustFS 镜像，以及离线 npm 缓存。每次换用未占用的运行名。输出写入 `tests/P1-23/.runtime`，工具场景将 JSONL 写到标准输出。

```powershell
npm.cmd --prefix web run build
node tests/P1-23/replay.mjs
node tests/P1-23/questions.mjs
python tests/P1-23/web.py check
python tests/P1-23/tool_web.py dual
git archive -o tests/P1-23/.runtime/base-web.zip cf0a872 web
python -m zipfile -e tests/P1-23/.runtime/base-web.zip tests/P1-23/.runtime/base-web
npm.cmd --prefix tests/P1-23/.runtime/base-web/web ci --offline --no-audit --no-fund
npm.cmd --prefix tests/P1-23/.runtime/base-web/web run build
python tests/P1-23/timing.py pair tests/P1-23/.runtime/base-web/web/dist
```
