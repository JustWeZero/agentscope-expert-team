# Chat Completions 兼容性专项

测试从本地提交 `40d5b7d` 开始。现状探针先跑，再修改生产网关。[旧版观测](before.jsonl)中，固定 DeepSeek 路由以外的真实连接和受控端的 /v1 前缀均被拒绝。默认流式可用，遇到严格服务不接受 stream_options 时失败。JSON 响应被拒绝。工具参数可分片，但 JSON 转义后的嵌套凭据曾被接受。原探针用合成秘钥且不保留正文。

| 协议 | 当前结论 | 范围 |
|---|---|---|
| Chat Completions | 支持受信部署预置的自定义 Base URL、API Key 和 Model ID | 发送 messages。支持单个 choice 的 SSE 或 JSON，校验模型、生成号、完成原因、工具参数和可选用量 |
| 旧版 Completions | 不支持 | 无 prompt 到 text 适配。拒绝把 /v1/completions 当成 Chat 基址 |
| Responses | 不支持 | 无 input、output 和响应事件适配。拒绝把 /v1/responses 当成 Chat 基址 |

## 受控 HTTP 和 PostgreSQL

管理员为成员发布固定连接和专家，成员通过任务准入取得执行票。按已冻结的步骤调用网关。每笔重入同一步，结果须为 already_registered 且对端增量为零。测试连接只使用回环与合成密钥。DNS 注错使用测试替身，未向公网发包。

| 复测 | 证据与结果 |
|---|---|
| /v1/chat/completions、同名异源 | [两套服务](after.jsonl)使用 team/custom:7b，不同基址与凭据。收到 15 和 2 次。换模型拒绝，解析期间撤权无发送 |
| 可选参数 | 默认携带用量选项，严格服务拒绝时仅 1 次 POST。另发独立配置，省略选项后成功，缺用量保持未知 |
| SSE、JSON、工具 | 文本分段、心跳、usage 尾帧、[DONE]、JSON assistant、两段函数参数和单个 JSON 工具调用均核对。转义回显、错误用量、无完成原因、断流及缺终帧拒绝。仅解析，不执行工具 |
| 权限、超时和异常 | [既有受控回归](after-controlled.jsonl)覆盖错版本、停用、拒绝、限流、5xx、超时、取消、跨帧回显、终帧异常、撤权和去重。[执行故障](../faults.jsonl)另测进度后失去租约 |
| DeepSeek 官方 | 保留固定官方端点、thinking 关闭和旧默认签名。受控 HTTP 检查请求结构。[历史实测](../../P1-11/final-live.jsonl)重新离线核账，成功 5 次，撤权后新增 0 次。当前没有授权官方凭据，未发起本轮官方请求 |

[配对复测](review.md)按相同发布配置比较原路径。公网 HTTPS 测试只验证基址、DNS 策略、Host 与 TLS 主机名参数，未验收真实公网服务、后台计费或完整多供应商能力。个人导入与管理留给 P1-20。

## 复现

以仓库根目录为工作目录，已准备 P1-04 本机 PostgreSQL 二进制、锁定的 Python 环境。初始探针在原代码的隔离归档中运行，复制 run.py、peer.py 到对应相对路径，命令追加 `--before`。不要在现有工作区重置文件。现版命令如下。

```powershell
uv run --frozen python -X utf8 tests/P1-13/compat/run.py
uv run --frozen python -X utf8 tests/P1-11/run.py
uv run --frozen python -X utf8 tests/P1-11/reconcile.py tests/P1-11/final-live.jsonl
uv run --frozen python -X utf8 tests/P1-13/compat/paired.py
```

真实连接仅限已获授权的本机 vLLM。按[首次运行](../../../docs/runbooks/first-run.md)备料，使用与启动器一致的独立随机密钥文件、单端口和只读权重。设置 AET_TEST_VLLM_PORT、AET_TEST_VLLM_KEY_FILE 后逐项运行。命令会发起真实推理。

```powershell
uv run --frozen python -X utf8 tests/P1-13/compat/live.py json sse
uv run --frozen python -X utf8 tests/P1-13/compat/live.py tools
```

工具探针仅在验收进程内向已授权请求附加 lookup 函数声明并记录参数片段长度。真实请求仍经冻结绑定、网关、授权重查和同一步去重。平台不会向单专家开放工具。

## 2026-12-27 本机 Qwen3.5-9B 现场

用户授权的四个 BF16 分片在 WSL 的 /home/lzj/work/models/Qwen3.5-9B，按[摘要](qwen.sha256)识别。Docker Hub 官方 [latest 索引、AMD64 平台与 38 个不同压缩层](dockerhub.jsonl)共 10,151,028,340 字节。常规拉取停滞，改为从同一官方仓库按清单分段获取，逐层校验 SHA-256，导入 Docker Desktop 后另核对 41 个文件系统层。只读挂载原目录，使用 vLLM 0.36.0 的 [在线量化](https://docs.vllm.ai/en/latest/features/quantization/online/)，262 层采用 fp8_per_tensor，限文本和 2,048 token 窗口。RTX 4090 Laptop GPU 16,376 MiB，驱动 621.47。[加载摘要](vllm.log.txt)记录模型加载占用 10.28 GiB。此数字不含全部运行期开销。未比较量化前后质量。

[现场快照](onsite.jsonl)按阶段记录只读挂载、单个回环端口、容器、加载参数、GPU、访问日志计数和 vLLM 指标。模型列表未授权返回 401，授权后核对服务名。网关收据和输出通过数据库核实。以下累计次数按同一个新容器的访问日志计算。

| 操作 | 新增 POST | 累计 | 观测 |
|---|---:|---:|---|
| [JSON 和 SSE](live.jsonl) | 2 | 2 | JSON 42/9 token。SSE 42/8 token，7 次可见增量，首块 113.6 ms，终帧完整。两笔再次登记同一步均拒绝 |
| [工具请求](tools.jsonl) | 1 | 3 | 302/27 token。5 块参数长度依次为 0、10、4、4、2，拼出 lookup 的 city=Hangzhou，实际工具执行 0 次 |
| [P1-13](../live.jsonl) | 1 | 4 | 40/11 token，1 个答复，1 份检查点 |
| [P1-14](../../P1-14/live.jsonl) | 2 | 6 | 完成一次 42/39 token，再取消一次。刷新和重开无额外 POST |

6 个不同的网关号、HTTP 请求号和生成号。完成 5 次，取消 1 次。HTTP 200 仅表示开始返回响应。服务稳定后运行中与排队均为 0，stop=5，abort 指标仍为 0。能确认平台取消生效、连接关闭、没有交付第六个结果。服务没有提供该笔的独立终止确认，用量保持未知，不能推断停止计费。[离线核账](reconciled.jsonl)可用 `uv run --frozen python -X utf8 tests/P1-13/compat/reconcile.py` 复跑。[采集脚本](observe.py)只记录白名单字段和模型日志中是否含本轮密钥，不存密钥和原始日志。
