# P1-14 正式页面验收

从空库迁移、建立独立测试账号，启动与[开发入口](../../deploy/dev/first_run.py)共用的执行循环。生产构建由正式 FastAPI 提供。页面只可选择当前范围内发布的专家。下方首轮记录对应原单轮版本，多轮与上下文验证见本页末尾。桌面 1366 × 850，窄屏 390 × 844。邀请尚未交付，实验用同一组织的 owner 和 member 两个隔离成员。

## 受控回归与边界

- [事件单测](stream.jsonl)用超过 JavaScript 精确整数范围的事件号验证重复、倒序、缺口、其他任务、其他尝试及终态后的迟到帧。
- [确定性任务](deterministic.jsonl)和[受控 HTTP 任务](controlled.jsonl)各重复 5 轮。每轮新建、读取进度或答复、刷新、关页、同会话从原 URL 重开。网络记录包含方法、路径、状态码和请求号。CDP 记录 SSE 事件号、前序号、类别、增量长度和时间。每条成功任务恰好 1 次网关调用、1 份检查点、1 条 task.done。刷新和重开额外模型调用 0 次。
- 受控首轮关闭 EventSource，并让首次重读快照的 GET 收到 503 unavailable。浏览器恢复到新的快照水位，再收到剩余事件。另一次发送在服务端受理后将响应替换为 503 unavailable，同时中断收据查询。刷新后使用原键查回唯一任务，未重发。合成服务只用于故障和重复场景。
- 另一条任务在生成中点击取消，164 ms 后看到已取消。刷新仍为已取消，无最终答复或检查点。另一账号打开原链接得到 404。撤销成员权限后，活动页和已完成任务页的内容均清除。浏览器未捕获脚本异常。

[新对话](controlled-new.png) · [首条进度](controlled-progress.png) · [完成](controlled-answer.png) · [取消](controlled-cancelled.png) · [窄屏](controlled-narrow.png)

## 浏览器计时

从点击发送到首个可见进度、完成答复，另在刷新及新标签页导航后计到可见答复。读取浏览器 performance.now 和 requestAnimationFrame，单位 ms，以下均取五轮中位数。受控端故意延迟分片，首轮另含故障。主线无发送专家消息的可比页面。

| 同场景 | 点击至进度 | 点击至完成 | 刷新 | 重开 |
|---|---:|---:|---:|---:|
| 确定性 | 3,580.8 | 4,128.8 | 136.3 | 165.2 |
| 受控 HTTP | 3,480.0 | 5,279.7 | 148.7 | 167.2 |

已有页面按相同 P1-07 流程对比。首开、登录、同会话重开，从[原提交](../P1-13/baseline/README.md)的 112.5、379.4、120.8 ms 到[当前版本](../P1-13/regression.jsonl)的 78.6、245.2、96.5 ms。基线为 Windows 11、Python 3.12、Chromium 161、生产构建、独立 PostgreSQL 15。两轮均在同一开发机串行操作。系统负载与密码派生时延会变动，未据此认定提速。

## 复现

按[首次运行](../../docs/runbooks/first-run.md)备料，并预装锁定 Playwright 的 Chromium。以下命令从仓库根运行。

```powershell
$env:AET_WEB_DIST = Join-Path $PWD ('.runtime/web-' + [guid]::NewGuid())
npm --prefix web run build -- --outDir $env:AET_WEB_DIST
node tests/P1-14/stream.mjs
uv run --frozen python -X utf8 tests/P1-14/browser.py deterministic --rounds 5
uv run --frozen python -X utf8 tests/P1-14/browser.py controlled --rounds 5
```

已获本机推理授权、vLLM 服务就绪且设置 AET_TEST_VLLM_PORT、AET_TEST_VLLM_KEY_FILE 后，运行 `uv run --frozen python -X utf8 tests/P1-14/browser.py live`。该命令发起一次真实对话和一次生成中取消。2026-12-28 项目负责人确认基本功能通过，中止复审，细节后续完善。

## 本机真实模型

[启动脚本现场](launcher.jsonl)单独通过正式入口登录并确认“简答专家”可选，没有触发推理。浏览器验收在另一个空库实例中运行，复用正式构建、相同开发驱动和已启动的 Qwen3.5-9B。[真实记录](live.jsonl)含浏览器交互、网关与数据库结果、CDP 增量和网络请求。该轮从发送到进度 3,956.2 ms，至答复 6,140.3 ms。38 条增量后恰好一条答复，刷新 166.4 ms，关闭后重开 220.6 ms，答复相同。

第二次提问收到 16 条入库增量后取消，点击至取消可见 165.2 ms。模型调用为 execution_revoked，答复和检查点均为 0。刷新仍为已取消。另一成员打开成功任务 URL 返回 404。两次页面提交对应[服务日志](../P1-13/compat/onsite.jsonl)新增两次 POST。供应端未单独确认 abort，取消用量未知。单轮实测不推断长期性能。

[新对话](live-new.png) · [流式进度](live-progress.png) · [完成答复](live-answer.png) · [生成中取消](live-cancelled.png) · [窄屏重开](live-narrow.png)

## 多轮对话与上下文

正式构建和独立实验的启动方式与上文一致。运行 `uv run --frozen python -X utf8 tests/P1-14/turns.py controlled` 和 `uv run --frozen python -X utf8 tests/P1-14/compact.py controlled`。仅在授权本机模型服务就绪时改用 live。测试在独立空库中创建及删除测试会话。

- [真实对话](turns-live.jsonl)和[受控对话](turns-controlled.jsonl)覆盖标题修改与刷新、连续提问、旧链接重开、窄屏显示和删除。用户只可在自己所在范围操作。未登录授权的跨成员请求、缺少写入头、空标题均被拒绝。删除后任务快照、事件、SSE、收据、旧会话追加均返回 404。页面及 API 不含提前加入的供应商管理。
- [真实压缩](compact-live.jsonl)使用 Qwen3.5-9B 的 2,048 Token 窗口。首轮使用 1,473 Token，占 71.9%。下一轮压缩后使用 99 Token，占 4.8%。再追问使用 122 Token，仍能正确回答第一轮的随机六位编号。三轮提交共调用模型四次，生成一次摘要，累计 3,265 Token。页面保留全文。不同问题的压缩比例和事实保留情况会有差异。
- [受控压缩](compact-controlled.jsonl)在摘要生成中断流，不重试、不覆盖旧历史。用户发起新问题后验证压缩和复用。生成中删除，第二个标签页同步清空。数据库中的会话、任务、修订、事件正文、派发、摘要和检查点均清除，收据不再保留输入摘要和可查编号。对象桶实际内容按现有宽限期和实验环境生命周期回收，没有验证生产环境后台清理。
- [故障回归](browser-regress.jsonl)覆盖断流、首次快照 503、提交回执丢失、撤权后清除活动页面及历史页面。[网关对照](perf-turns.jsonl)与本地版本 40d5b7d 各测 30 次单轮受控请求，含预热和剖析共 64 次 POST 和 64 条账本。各批次总耗时中位数的中位数分别为旧版 15.33 ms、当前 14.81 ms。该对照不含历史查询、分词或真实推理。

独立审查后改用受限数据库函数执行级联删除。仅在新摘要与本轮答复一同提交后更新压缩次数。累计用量包含供应商报告的摘要开销，缺报时显示已知部分或未知。完整分级后台压缩和个人搜索仍在 P3-11。

### 模型返回的思考过程

在隔离环境中运行 `turns.py live` 与 `turns.py controlled`。沿用上面的启动条件，迁移至 0012。浏览器检查关闭时隐藏、实时展开、开始回答后收起、手动展开、刷新重开、追问、取消和成员隔离。证据仅记思考文本长度。

- [本机 Qwen3.5-9B](reasoning-live.jsonl) 3 次调用。第二轮低强度收到 207 个字符，正文单独显示。第三轮取消。
- [受控服务](reasoning-controlled.jsonl) 4 次调用，校验思考文本不进入后续输入。[网关专项](reasoning.jsonl) 运行 `uv run --frozen python tests/P1-14/reasoning.py`，覆盖两个字段名、流式和非流式、重复字段与 8 个凭据边界场景。[流事件归并](stream.jsonl) 运行 `node tests/P1-14/stream.mjs`。
- [兼容性回归](reasoning-compat.jsonl)和[配对对照](reasoning-paired.jsonl)沿用 P1-13 的受控服务。基线 40d5b7d 与工作区各 30 次，网关耗时中位数分别为 6.85 和 7.33 ms。含预热和分析在内共 64 次请求，对应 64 条账本记录。该对照不衡量真实模型生成速度。
