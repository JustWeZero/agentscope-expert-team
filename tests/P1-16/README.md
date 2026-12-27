# P1-16 离线注册与邀请

2026-12-28 本地验证。新安装默认开放注册，已有组织保留原策略。邮箱只用作本地账号名。管理员当面或离线转交邀请码。自动化检查通过，项目负责人尚未确认实际页面。

身份代码为 `03d46af`，在此基础上加载集成分支的 0017、0018、0019 和对应授权。每份日志首行的 `sources_lf` 记录实际文件摘要，包括构建产物、迁移、授权与脚本。环境为 Windows 11、Python 3.12.10、Chromium 161.0.8219.4、PostgreSQL 15.20、READ COMMITTED，fsync 和同步提交均开启。使用独立回环端口、临时数据库、合成账号和正式 Web 构建。未调用外部业务服务或对象存储。

## X01 核对

| 用例 | 操作与结果 | 证据及行号 |
|---|---|---|
| X01-16a | 从 0015 已有组织升级并重跑迁移。原所有者和普通成员保留，原组织关闭注册。身份角色不能修改到期时间、成员角色或直接查成员表。数据库拒绝冒领和第二次兑换。 | [升级复测](upgrade.py) |
| X01-16b | 空库注册和读取策略均为 409。缺安装密钥及错误密钥均为 403，正确设置仅产生一位所有者。匿名管理为 401，跨源写为 403，越权字段和非法角色为 422。 | [接口](api-19.jsonl) 2 至 36 |
| X01-16c | 默认开放。无需邀请码建号，身份为 member。所有者和新成员进入同一公共空间 1，个人空间分别为 2、3，互相切换均为 403。拒绝重复邮箱和普通成员管理。浏览器切到个人空间后重登仍在 3。 | [接口](api-19.jsonl) 37 至 54，[浏览器](onsite-19.jsonl) 3 至 17 |
| X01-16d | 管理员切换关闭和仅邀请模式。缺码、错邮箱、伪造角色、过期码、开放模式传无效码均被拒绝。签发至过期正好 86,400 秒，按库时钟在到期时失效。过期反例由测试库管理员直接插入到期记录。 | [接口](api-19.jsonl) 35 至 36、55 至 87 |
| X01-16e | 给管理员的邀请 1 在写入会话后阻塞。终止 PostgreSQL 后端 98，客户端收到 503，账号、空间、成员、会话计数回到原值，邀请仍未用。相同请求重试为 201，角色 admin。重复使用为 403。关闭后新邀请不能兑换，已有成员和管理员仍可登录。 | [接口](api-19.jsonl) 73 至 113 |
| X01-16f | 在另一空库通过管理页签发成员邀请 1。浏览器注册后端 89 持锁，API 后端 90 等待。放锁后浏览器 201、API 403。按邀请 ID 关联账号计数为 1，再次兑换仍为 1。关闭注册后旧表单被拒绝，已有账号可登录。 | [现场](onsite-19.jsonl) 24 至 45、78 |
| X01-16g | 两个标签页共享旧会话时，策略写入和注册原先存在锁序冲突。修复后两者先锁组织行，再处理会话。注册先提交使旧会话失效，策略修改返回 401。关闭先提交时注册返回 403。 | [独立并发复测](independent/races.py) |

[开放注册](screenshots/signup.png) · [管理员设置](screenshots/manager.png) · [离线复制](screenshots/copy.png) · [使用邀请码](screenshots/register.png) · [关闭后登录](screenshots/closed.png) · [窄屏截图](screenshots/)。浏览器用内存接收 `clipboard.writeText`，比对邀请码后通过真实 HTTP 兑换。未写系统剪贴板，未验证操作系统授权弹窗。截图遮住原始邀请码。

## 双窗口核对空间

首次人工体验中，所有者与普通成员均能进入公共空间。原界面只有类型名，空库无专家，无法区分同名空间。修订后，侧栏和对话页顶部都显示服务端返回的空间编号。公共空间共用，个人对话仍独立。无需发布专家即可验证空间成员权限。

1. 普通窗口和隐私窗口使用同一审阅地址、同一端口，分别登录所有者与普通成员。公共空间编号应相同，个人空间编号应不同。分别切换到各自个人空间并刷新，核对顶部编号。
2. 两个窗口各打开同一服务下的 `/spaces.html`。核对登录账号不同，互填对方显示的“公共编号/个人编号”组合。页面只在本机审阅夹具提供，不注册生产路由。
3. 两边均应提示公共编号相同、所填个人空间未列出、服务器拒绝切换（403），当前空间不变。不存在的编号也会被拒绝，请核实对方确实能进入所填的空间。

[浏览器脚本](spaces.py)在独立空库用两个 Chromium 会话实测。公共空间同为 1，个人空间分别为 2 与 3。所有者切到 3、成员切到 2 均为 403 forbidden，复读身份确认原账号、可见列表与当前空间不变。[请求记录](spaces.jsonl) · [所有者](screenshots/owner-public.png) · [普通成员](screenshots/member-public.png) · [窄屏拒绝结果](screenshots/member-denied-narrow.png)。编号只用于本次样本。2026-12-28 项目负责人确认核验通过。

## 耗时

两端按 [P1-07](../P1-07/browser.py) 同一流程各测 5 轮。每端仅一个账号，每轮使用全新浏览器上下文，并发度 1。首开等待登录表单可用，提交登录等待当前个人空间和退出按钮可用，再重开同一个会话。请求取 Resource Timing 的 requestStart 至 responseEnd，以请求号匹配 ASGI 的收发记录。所有登录均为 200。

| 毫秒，中位数及范围 | [d6bb697](paired-19-baseline.jsonl) | [候选版，0019](paired-19.jsonl) |
|---|---|---|
| 首开 | 98.8，85.7 至 132.5 | 82.4，76.2 至 131.5 |
| 登录交互 | 252.4，231.4 至 311.9 | 258.2，224.2 至 319.5 |
| 登录请求 | 231.3，212.6 至 285.9 | 236.7，207.8 至 294.9 |
| 重开 | 108.7，94.0 至 112.2 | 106.4，88.4 至 122.0 |

两版逐轮交替，登录交互和请求均约为基线的 1.02 倍。按请求号计算服务端耗时中位数分别为 230.8、236.0 毫秒。单独的登录探针测得 PBKDF2 占线程 CPU 218.75、187.5 毫秒，同次 HTTP 总耗时 248.19、232.36 毫秒。两组分布重叠，未观察到持续超过 1.2 倍的回归。

开放注册无主线基线。[5 轮实测](onsite-19.jsonl) 每轮用新的本地账号，点击到公共空间可用中位 249.4 毫秒，范围 232.3 至 250.2。注册请求中位 232.0 毫秒，范围 216.8 至 233.2。并发兑换包含人为阻塞，单列为 304.0 和 286.0 毫秒。

## 异常与复测

- 首次运行基线脚本时导入 P1-06 的同名 run 模块，缺少 DIST，未产生采样。改用 P1-07 服务后保留[变更前 5 轮](baseline.jsonl)。
- [第一次现场](history/onsite-initial.jsonl)和[诊断复现](history/onsite-button.jsonl)均因复制按钮缺少可访问名称而超时。移除子节点的 status 角色，改用 aria-live，随后按按钮名称操作通过。
- 0016 版本的[第一次候选测量](history/candidate-pre.jsonl)、[提交后测量](history/candidate.jsonl)和[锁修复后测量](history/login-final.jsonl)分别为 240.4、284.6、357.1 毫秒。最后一次高于变更前 276.9 毫秒的 1.2 倍。原因未能单独定位，保留全部样本。改为同机逐轮交替后，[主线](history/paired-16-baseline.jsonl) 232.4 毫秒，[候选](history/paired-16.jsonl) 237.9 毫秒。0019 也按此方法复测。
- [原 P1-07 脚本](history/regression-p107.jsonl) 116 条通过。另存 0016 时代的[接口](history/auth-final.jsonl)和[浏览器](history/onsite-final.jsonl)结果，便于区别 0019 变更前的关闭默认值。

## 复现

在仓库根目录运行。需已有锁定依赖、Chromium、Docker 和 [P1-06](../P1-06/cluster.py) 指定的本地 PostgreSQL 镜像。每次使用新样本名。测试输出保存在本目录的 `.runtime` 下。测试清理当次容器，保留脱敏日志。

```powershell
npm.cmd --prefix web ci --offline --no-audit --no-fund
npm.cmd --prefix web run build
python tests/P1-16/upgrade.py
python tests/P1-16/auth.py api-replay
python tests/P1-16/onsite.py onsite-replay
python tests/P1-16/spaces.py spaces-replay
python tests/P1-16/login.py login-replay
```

交替复测使用独立的基线检出目录。脚本会复制本项的 lab.py 和 login.py 到该目录。

```powershell
git clone --local --shared --no-checkout . .runtime/tmp/d6bb697
git -C .runtime/tmp/d6bb697 checkout --detach d6bb697
npm.cmd --prefix .runtime/tmp/d6bb697/web ci --offline --no-audit --no-fund
npm.cmd --prefix .runtime/tmp/d6bb697/web run build
python tests/P1-16/paired.py .runtime/tmp/d6bb697 paired-replay
```

人工审阅运行 `python tests/P1-16/review.py`，打开终端显示的回环地址。该进程只为独立空库显式开启免安装密钥。用合成邮箱和自定测试密码完成首次设置，在第二个浏览器上下文查看默认注册入口。所有者从侧栏的“注册与邀请”切换策略并生成邀请码。各次审阅使用独立 Cookie 名，避免覆盖同一回环主机的其他会话。按 Ctrl+C 或执行终端显示的 New-Item 命令即可停止并回收容器。停止后测试数据失效，日志中的 PASS 只代表正常退出。
