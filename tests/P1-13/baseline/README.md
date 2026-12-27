# P1-13 与 P1-14 的改动前基线

2026-12-27 在提交 `40d5b7dd58ab52c2133c3e757f7a602137220f12` 的隔离归档顺序运行两套原验收，均通过。每项计时取 5 个成功样本。此提交已有登录和任务 API，单专家执行、浏览器发消息和首条流式进度无可比基线。

| 路径 | 中位数（ms） | 最小至最大（ms） |
| --- | ---: | ---: |
| Chromium 首开至登录表单可用 | 112.5 | 107.2 至 123.2 |
| Chromium 点击登录至个人空间可用 | 379.4 | 364.8 至 389.8 |
| Chromium 登录网络请求 | 362.7 | 353.8 至 376.4 |
| 同一会话新页重开至个人空间可用 | 120.8 | 109.0 至 131.0 |
| 任务提交，服务端 | 72.37 | 59.51 至 90.25 |
| 同键重放，服务端 | 54.82 | 44.09 至 61.01 |
| 任务提交，客户端 | 73.54 | 60.52 至 91.49 |
| 同键重放，客户端 | 56.09 | 44.77 至 61.96 |

[P1-07 样本](P1-07.jsonl)由 Chromium 在浏览器内记录可用帧，服务由 Uvicorn 提供 Vite 生产构建。每轮新建浏览器上下文，验证表单可用、登录响应 200、个人空间可见、同会话重开及退出。每轮首次匿名身份查询预期为 401。另一次登录探针总计 336.2 ms，其中密码派生占 303.1 ms。

[P1-08 样本](P1-08.jsonl)由 HTTPX 经回环向真实 Uvicorn 发出任务提交和同键重放。服务端从 ASGI 调用计至响应消息，客户端计入回环往返。10 次请求均 200。每轮提交和重放返回同一收据，数据库每键仅新增一个根任务和一个初始派发。另 5 次提交探针中，两次数据库连接建立耗时合计中位数为 37.64 ms，探针整体服务端中位数为 83.49 ms。

样本来自单机单请求。Windows 11、32 个逻辑处理器，运行前 3 次全机 CPU 使用率约 4% 至 11%。Python 3.12.10、Node.js 22.19.0、Vite 6.4.6、Playwright 1.66.1、Chromium 161.0.8219.4、Uvicorn 0.58.0、psycopg 3.3.11、HTTPX 0.29.0。各组使用独立 PostgreSQL 15.20 容器，READ COMMITTED，fsync 与同步提交开启。回环服务使用合成夹具，外部业务请求为 0。判断回归时在同一环境复跑两侧，按开发计划核对超过基线 1.2 倍的结果。

## 复跑

在原仓库根目录使用 PowerShell。预备已有的锁定 `.venv`、`web/node_modules`、匹配 Chromium 和本地固定镜像。临时 Git 元数据供两个原脚本读取提交号。

```powershell
$repo = (Get-Location).Path
$head = (git rev-parse 40d5b7d).Trim()
$objects = (git rev-parse --path-format=absolute --git-path objects).Trim()
$fixture = 'postgres@sha256:d8b7ec839863b06e7767043b78fe457abac4a467d515669f33db72fa6a232f0d'
docker image inspect $fixture --format '{{.Id}}'
if ($LASTEXITCODE -ne 0) { throw '固定镜像未缓存' }

$scratch = Join-Path ([IO.Path]::GetTempPath()) ('aet-p113-baseline-' + [guid]::NewGuid().ToString('N'))
$tree = Join-Path $scratch 'tree'
New-Item -ItemType Directory -Path $tree | Out-Null
git archive --format=tar -o (Join-Path $scratch 'baseline.tar') $head
if ($LASTEXITCODE -ne 0) { throw 'git archive 失败' }
tar -xf (Join-Path $scratch 'baseline.tar') -C $tree
if ($LASTEXITCODE -ne 0) { throw '解包失败' }
git -C $tree init --quiet --template=
[IO.File]::WriteAllText((Join-Path $tree '.git/objects/info/alternates'), $objects + "`n")
git -C $tree update-ref --no-deref HEAD $head
if ((git -C $tree rev-parse HEAD).Trim() -ne $head) { throw '提交号不匹配' }

Copy-Item -LiteralPath (Join-Path $repo 'web/node_modules') -Destination (Join-Path $tree 'web') -Recurse
Push-Location (Join-Path $tree 'web')
$env:NODE_ENV = 'production'
node node_modules/vite/bin/vite.js build
$buildExit = $LASTEXITCODE
Pop-Location
if ($buildExit -ne 0) { throw 'Web 构建失败' }

$python = Join-Path $repo '.venv/Scripts/python.exe'
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONPATH = ''
Push-Location $tree
try {
    & $python -X utf8 tests/P1-07/run.py
    if ($LASTEXITCODE -ne 0) { throw 'P1-07 失败' }
    & $python -X utf8 tests/P1-08/run.py
    if ($LASTEXITCODE -ne 0) { throw 'P1-08 失败' }
} finally { Pop-Location }
```

在临时归档的 `tests/P1-07/.runtime/evidence.jsonl` 和 `tests/P1-08/.runtime/*.jsonl` 核对末行 `PASS` 与 `shutdown: true`。摘取 P1-07 的 `browser_sample`、`browser_summary` 和 `login_probe`，以及 P1-08 的 `submit`、`replay`、`single-*` 账本计数和连接探针。此处保留计时、状态和计数，已移除账户、请求正文、收据标识和请求号。
