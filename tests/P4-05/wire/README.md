# P4-05 出站协议实测

在仓库根目录使用项目 Python 环境运行。仅用回环端口和临时令牌，不读数据库。

```powershell
python -m pytest -q tests/P4-05/wire tests/P4-01/test_security.py
python tests/P4-05/wire/timing.py
```

## 版本与互操作边界

按 [A2A 1.0.0 规范第 3、4、9、11 节](https://a2a-protocol.org/v1.0.0/specification/)、[协议原始定义](https://github.com/a2aproject/A2A/blob/v1.0.0/specification/a2a.proto)和 [Python SDK 的 RestTransport、JsonRpcTransport 文档](https://a2a-protocol.org/latest/sdk/python/api/a2a.client.html)核对请求、事件、错误与卡片字段。两种绑定均发送 `A2A-Version: 1.0`，使用项目的受控 HTTP 出口。未引入 SDK 运行依赖。未验证第三方生产服务。

- 卡片与服务基址分别注册在部署网络策略中，两者同源且使用非根路径。支持匿名或 HTTP Bearer，按服务基址复核证书指纹。测试的明文 HTTP 仅限回环。拒绝跨源地址、重定向、必需但不支持的扩展、租户专属接口及其他版本。
- HTTP+JSON 支持纯文本、Markdown、PNG、JPEG 原件。每件最多 1 MiB，单帧图像最多 2500 万像素。线路响应另有 2 MiB 总上限。JSON-RPC 仅传文本内容。拒绝 URL 和任意结构化内容，不自动提取文字代替文件。
- 协议未规定路由至某个技能或回答某个问题的单独字段。新任务的技能 ID 写入普通文本部分。回复前用 GetTask 核对任务、上下文、待答状态和问题消息 ID，随后携带原任务 ID、上下文 ID 和新消息 ID。已完成任务的后续对话仅续接上下文。
- 每次订阅从对端的任务快照开始组装。相同 SSE 事件 ID 只能重放同一内容。断流不重发任务，未确认的分片不会交付。此处仅验证网络适配层，账本恢复、文件授权、真实主管和页面验收由集成场景另验。

## 证据

代码 `b74054b` 的 [pytest 输出](pytest.txt)记录 47 个协议测试和 18 个原安全边界测试全部通过。独立对端 [a2a_wire_peer.py](a2a_wire_peer.py) 使用标准库 HTTP 服务。两种绑定各在第 4 帧后断开，再通过一次订阅读取 6 帧。核对请求序列与交错产物内容，均只提交一次，重复片段为 0。

[请求与首帧原始数据](timing.jsonl)来自 Windows 的本机回环，Python 3.12.10，单并发，每次新建连接。每种绑定预热 1 对，再交替执行 11 对。每对先用客户端读取至终态，再用主线 `30aa41a` 的原始传输实现重放同一报文并读至 EOF，逐帧核对响应。基线未实现 A2A。两组结束条件不同且区间重叠，无法据此判断性能提升或回退。

| 绑定 | 客户端中位数与范围 ms | 首帧中位数与范围 ms | 主线原始传输中位数与范围 ms |
| --- | --- | --- | --- |
| HTTP+JSON | 4.630（3.824 至 6.664） | 2.996（2.825 至 4.440） | 4.907（4.262 至 7.017） |
| JSON-RPC | 4.806（4.485 至 5.914） | 3.133（2.885 至 4.176） | 4.985（4.193 至 5.927） |

计时包含请求发送、网络读取和终态处理，不含卡片检测、发布与主管推理。独立运行 `python -m cProfile -s cumulative tests/P4-05/wire/timing.py` 可检查时间分布。剖析前 32 个逻辑处理器的负载为 12%，剖析显示 HTTP 发送和 Windows 异步连接读取、关闭占据主要时间。计时样本未启用剖析。
