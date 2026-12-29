# 导出离线 API 手册

在部署版本的应用根目录运行。使用与 API 进程相同的 Python 环境和配置。导出器从 `app.api:app` 读取注册路由和 Pydantic 模式，无须启动 HTTP 服务。保留 `contracts/export/` 和 `examples/`。

```sh
python -m contracts.export --prefix /aet --out .runtime/p6/api/site
```

将生成的 `index.html` 和 `openapi.json` 随同一版本分发。每次变更路由或代理前缀后重新生成。直接双击 HTML 即可阅读，不需要静态服务器。页面内的 OpenAPI、Python、Node.js、cURL 和 nginx 配置均可单独下载。

## 接入反向代理

将 [nginx 配置](../../examples/nginx.conf) 放入可信 HTTPS 站点，替换上游地址。前缀只传一次。部署在根路径时，省略 `--prefix`，相应移除 nginx 和 `AET_BASE` 中的 `/aet`。保留 SSE 的无缓冲转发。只信任已配置的入口代理转发的协议与主机。

## 走通一次主管任务

1. 以成员身份在目标空间签发个人密钥。通过受信任的本地方式设置环境变量 `AET_TOKEN`，不要写入脚本或历史记录。
2. 打开手册的「认证与空间」和「提交与断线续传」。查询本人 `GET /chat/targets`，选择已发布的主管，将 `resource_id` 和 `version` 设为 `RESOURCE` 和 `VERSION`。先核对授权范围和外发去向。下面的脚本执行真实请求。
3. 选用 [Python](../../examples/workflow.py)、[Node.js](../../examples/workflow.mjs) 或 [cURL](../../examples/workflow.sh)。三者参数相同。下例使用 Bash，另两种入口分别为 `node examples/workflow.mjs`、`bash examples/workflow.sh`。每个新命令使用不同的幂等键。

```sh
export AET_BASE=https://team.internal/aet
python3 examples/workflow.py submit "$RESOURCE" "$VERSION" "$KEY" "清点甲乙两仓"
# 保存收据中的 root_id 为 ROOT。收到收据时任务尚未完成。
python3 examples/workflow.py next "$ROOT" 0
# 保存已处理事件的 event_id 为 EVENT_ID，再从该游标重连。
python3 examples/workflow.py next "$ROOT" "$EVENT_ID"
python3 examples/workflow.py read "$ROOT"
# 只在 snapshot.questions 中出现对应问题时，用其 question_id 设置 QUESTION。
python3 examples/workflow.py reply "$ROOT" "$QUESTION" "$REPLY_KEY" "甲仓七箱"
python3 examples/workflow.py read "$ROOT"
```

`read` 返回任务快照、同一根下全部子任务和固定版本成果正文。没有成果时 result 为 null。若要重现先问甲仓、后拒绝乙仓工具的部分交付场景，运行[隔离验证](../../tests/P6-01/README.md)。现场主管的任务安排和结果取决于实际配置。

## 通过接口参考排查请求

选择「查找接口」，搜索 `/tasks/{root_id}/stream` 并选择 GET。把 root_id 填为 42。当前缀为 `/aet` 时，请求路径应显示 `/aet/api/v1/tasks/42/stream`，响应应为 `text/event-stream`。展开参数查看 Last-Event-ID。页面只组装路径和展示模式，不接收密钥，不发起网络请求。
