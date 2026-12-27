# P1-13 单个原生专家

从登录 API 到不可变对象读回，测试使用单并发、空库和单个执行槽。管理员向自己的公共空间成员范围分发一个固定版本的“简答专家”。登录主体通过任务 API 提交，独立调度器派发，由私有执行角色驱动断网的一次性 AgentScope 2.0.13 容器。环境、进程号、源码摘要、迁移、时刻和清理结果在各自原始记录中。接口协议另见[网关专项](compat/README.md)。

## 结果和反例

| 操作与预期 | 观察 |
|---|---|
| 未启动执行槽时发送，或只有基础槽 | 均拒绝，HTTP 503。无下游请求 |
| [确定性 API](deterministic.jsonl)连续提交五条新任务 | 每条一个调用登记、一个步骤清单和一条 task.done。重读同一根任务返回同一答复。无 HTTP 推理请求 |
| [受控 HTTP](controlled.jsonl)发送五条成功任务 | 五次授权 HTTP，网关、生成号、事件、清单和状态对象逐条对账。读回 AgentState 后核对请求 UUID，每条任务只有一次完成 |
| 断流、缺 [DONE]、工具候选、换模型 | 另有四次真实回环 POST，均无可交付答复和检查点。缺桶时不请求模型 |
| [执行故障](faults.jsonl) | 篡改用户上下文、候选返回后取消、终态写入后注错均无完成或检查点。超时返回 model_unknown。强杀槽进程后失败原因保留，末次扫描回收一只容器，剩余 0 |
| 8 秒租约，模型每 1.8 秒有进展，累计超过原租期 | 多次续租，1 笔成功。另一次响应停顿超过租期，旧代失权，新代接管后以 model_unknown 停止，合计 1 笔，残片不可见 |
| [驱动故障](driver_fault.jsonl) | 关闭平台执行数据库连接后，工作线程退出，槽正常注销，服务端无模型请求。下一次提交立即返回 503 |
| [容器探针](guest/check.jsonl) | 实际镜像通过隔离检查，32,000 字符输入输出往返、拒绝重复、超时销毁和基础模式回归。只验证 AMD64 新镜像 |

## 性能和回归

[变更前提交](baseline/README.md)没有可比较的单专家执行路径。新路径从提交前计到 run_once 返回，包含容器冷启动与销毁、平台发布和对象校验。五轮确定性中位 3,871.379 ms，五轮受控 HTTP 中位 4,179.454 ms。两种场景独立，均未使用公网服务，不能用来预测真实供应商时延。每轮成功都检查仅 1 个模型请求号、1 个最终答复和 0 条未消费发件。

[既有套件复跑摘要](regression.jsonl)保留 P1-06 至 P1-10、P1-12 的源码与原始记录摘要、样本和关停结果。P1-11 见[回归](compat/after-controlled.jsonl)。相同短消息、单并发、每组 5 轮。原任务提交的服务端中位耗时由 72.372 ms 到 72.158 ms，同键重放由 54.819 ms 到 59.368 ms。客户端分别由 73.535 ms 到 73.079 ms、56.092 ms 到 60.008 ms。均低于 1.2 倍排查线。P1-10 的同场冷启动、恢复比为 0.882 和 0.908。硬件与浏览器交互对照见[页面记录](../P1-14/README.md)。

## 复跑

按[首次运行](../../docs/runbooks/first-run.md)准备镜像、依赖与专用目录。命令在仓库根执行。每次实验各自创建和删除 PostgreSQL、RustFS、独立对象桶、会话和执行池。不要把共享服务的 DSN 注入这些命令。对已有环境的检查见[决策记录](decisions.tsv)。

```powershell
uv run --frozen python -X utf8 -m tests.P1-13.guest.check --context desktop-linux --arch amd64 --agent-image (Get-Content deploy/runner/offline/runner-amd64.id)
uv run --frozen python -X utf8 tests/P1-13/run.py deterministic
uv run --frozen python -X utf8 tests/P1-13/run.py controlled
uv run --frozen python -X utf8 tests/P1-13/faults.py
uv run --frozen python -X utf8 tests/P1-13/driver_fault.py
uv run --frozen python -X utf8 tests/P1-10/regression.py
uv run --frozen python -X utf8 tests/P1-10/run.py
uv run --frozen python -X utf8 tests/P1-12/bridge.py
uv run --frozen python -X utf8 tests/P1-12/run.py full
```

P1-10 的 regression 需要已有的 P1-04 本机包和本轮独立构建的 AET_WEB_DIST。用 [regression.py](regression.py) 依次传入前三个回归命令输出的独立目录和 full 的 JSONL 文件，重建脱敏摘要。已确认服务、授权范围、临时密钥和回环端口后，使用 `uv run --frozen python -X utf8 tests/P1-13/run.py live` 额外发送一次本机模型请求。

## 真实现场与版本说明

[真实单轮](live.jsonl)使用只读挂载的 Qwen3.5-9B。登录用户发送“只用一句中文说明杭州西湖在哪里。”网关请求号为 `468f2eea-4b93-4b42-a2db-884091b373c4`，服务生成号为 `chatcmpl-a137c4f03f83fd9b`。共 16 条事件，其中 10 条增量、1 条步骤完成、1 条终态。总时长 4,951.117 ms，网关首块 271.459 ms。独立读取清单和 AgentState，按对象版本键、摘要、长度及请求号复核，重开答复一致。[供应端核对](compat/README.md)有六次真实调用的分段统计。

首次启动器试图改写已创建账号的密码，被数据库不可变约束拒绝，当时未发送推理。改为建号时一次写入。受控和确定性记录早于这次开发夹具密码注入调整，应用代码和正式对话页与真实记录一致。真实 API 和浏览器使用修复后的夹具。清理后[环境对照](environment.jsonl)中原 17 个容器、8 个网络、71 个卷与开始时集合一致，原 .env 和 Web 构建入口摘要相同。保留本地镜像，移除本轮临时密钥和下载分段。
