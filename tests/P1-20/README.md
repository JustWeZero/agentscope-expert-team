# P1-20 个人模型与连接验证

在个人空间打开「个人模型」，选择部署方登记的供应商，输入访问密钥。可发现模型或直接输入模型 ID。模型 ID 区分大小写。同一供应商和模型 ID 每次保存产生一个新版本。选择 Chat Completions 或 Responses，按需设置流式返回、温度、上下文窗口、最大输出及推理强度。

保存后点击「验证模型」。一次验证最多发送两次推理请求，服务可能计入用量。第一步要求一次固定的只读工具调用，核对参数后生成随机八位数。第二步按原调用 ID 回填，只有模型正确复述才可手动发布。验证请求失联时先刷新列表，核对供应商记录。旧验证不会自动重发。失败和停用版本保留供核对，修正时另建新版本。

## 部署

运行全量数据库迁移后，以迁移所有者执行 [identity_grants.sql](../../db/identity_grants.sql)。服务端使用两个部署变量。

- `AET_MASTER_KEY` 是 32 字节的独立随机密钥，以 64 个十六进制字符提供。由部署方在仓库外保管和备份。同一数据库的服务进程应一致。直接替换会使既有凭据不可解密。
- `AET_MODEL_TARGETS` 是目标数组。配置为空时目录没有可选供应商。示例只演示格式，替换为现场获准目标与服务端可读的 CA 文件。浏览器只收到 id 与 label。

```json
[
  {"id":"local-vllm","label":"本机模型","base":"http://127.0.0.1:8000/v1"},
  {"id":"research","label":"研究内网","base":"https://model.example.test/v1","networks":["10.40.2.0/24"],"ca_file":"/run/aet/ca.pem"}
]
```

本机专用目标只接受 127.0.0.1 的非特权端口。内网服务使用 HTTPS 域名，并显式列出许可私网段。每次发送前核对全部 DNS 结果，连接使用已核对的 IP，TLS 校验原域名。禁用环境代理与重定向。变更供应商地址后旧版本不能向新地址发送原凭据。数据库只保存密文，解密时核对成员范围、连接、凭据版本及目标地址。

## 复测

从项目根目录使用已安装的锁定依赖、离线浏览器和本地 PostgreSQL 镜像。为每次运行分配新名字，保留断言。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $PWD.Path
$env:AET_WEB_DIST = Join-Path $PWD web/dist
$run = [guid]::NewGuid().ToString('N')
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe -B -m pytest -q tests/P1-20 tests/P1-15/b/test_model.py tests/P1-15/b/test_guest.py
.venv/Scripts/python.exe -B tests/P1-20/releases_api.py "$run-api"
.venv/Scripts/python.exe -B tests/P1-20/web.py "$run-web"
```

具备本地 GPU、锁定镜像与权重的 Windows 开发机可以运行 `pwsh -File deploy/dev/start.ps1 -VerifyModels`。脚本临时生成服务凭据，启动只读挂载的 Qwen3.5-9B 和隔离数据库，退出时清理该次容器和临时凭据。逐项查看 `.runtime/aet-qwen-*.jsonl` 的 probe 状态，脚本正常退出只表示测试过程完成。

## 证据

- [实机 vLLM 记录](qwen.jsonl)使用 Qwen3.5-9B。两种协议各一次工具查询，首轮和回填共四次 POST、四个不同服务端请求号。Chat Completions 的两次首帧分别为 1485 和 495 ms，Responses 为 1913 和 506 ms。单次观测包含权限检查，不用于宣称稳态性能。两份发布版在切到公共空间时禁止读取、验证和绑定，回到个人空间停用后再绑定被拒。
- [双账号 API](api.jsonl)独立创建同名版本，核对数据库密文、发布、绑定、隔离及停用。第三次验证使用另一人的凭据。最后一版的流缺终帧，重复提交被阻止。总共七笔请求。
- [协议与任务账本](protocol/README.md)覆盖两个协议的流式、JSON、工具结果回填、异常流、超时和逐次撤权。四组任务对照实际请求号。耗时对照只使用相同受控端点。
- [浏览器流水](web.jsonl)与[导入](screenshots/import.png)、[窄屏发布](screenshots/published-narrow.png)、[失联](screenshots/lost-response.png)、[缺终帧](screenshots/failure.png)记录两名普通成员导入同名模型。缺终帧未重发，原发布版仍可用。新增入口无历史同路径可比。
- [网络测试](test_network.py)用临时私有 CA 与域名证书完成真实 TLS 握手、发现和工具回填。仅该测试将受控地址替换为回环，未安装系统证书。无指定 CA 时连接失败。另测混合 DNS、越界目标、端口和重定向。
- 离线现场缺少已授权的 DeepSeek Flash 与 SGLang 端点，保留未验证状态。历史公网结果不替代现场结果。
