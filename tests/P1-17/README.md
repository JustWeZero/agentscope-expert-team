# P1-17 工作空间与成员隐私

2026-12-28 在 Windows 11、Python 3.12.10、Chromium 161.0.8219.4 和 PostgreSQL 15.20 上验证。每个脚本使用独立的回环端口、临时数据库和合成账号。前端使用正式构建。数据库隔离级别为 READ COMMITTED，开启 fsync 与同步提交。

## X02 和 X03

| 用例 | 操作与结果 | 证据 |
|---|---|---|
| X02-17a | 0019 原所有者和组织管理员升级到 0020 并重跑迁移。两人的会话、个人空间与 scope 编号保持不变。只有所有者默认管理公共空间。身份服务无权直接读 membership 或 conversation。 | [升级脚本](upgrade.py) |
| X02-17b | 同邮箱三人并发注册得到 201、409、409。随后 9 次成功登录，错误密码没有消耗邀请。重复注册仍为 409。两个账号始终只有两个个人空间，多建 0 个。 | [登录与重放](landing.jsonl) |
| X02-17c | 本地账号登录先接受最近一条有效空间邀请，其次选择有权进入的链接、上次空间、公共空间。过期邀请、他人的个人空间、已归档或撤权的目标均跳过。显式越权切换仍为 403。 | [登录](landing.jsonl) · [双窗口](panel.jsonl) |
| X02-17d | 归档与删除公共空间未提供替代均为 409。不能改用本人个人空间、已归档空间或原公共空间。选择另一受管理的共享空间后，3 个原有效成员及新注册用户都进入新的公共空间。 | [接口](access.jsonl) · [替代公共空间](screenshots/replacement-narrow.png) |
| X03-17a | 普通成员和仅有组织管理权的用户只能在成员列表看到本人的邮箱。空间管理员可见有效成员邮箱。邀请候选接口对非空间管理员返回 403，对仅有空间权限者省略邮箱。兼有两项权限者可见。降级后候选接口立刻拒绝，并撤回由该用户发出的待加入邀请。 | [接口](access.jsonl) · [普通成员](screenshots/member-narrow.png) · [管理成员](screenshots/owner.png) · [邀请](screenshots/invited-narrow.png) |
| X03-17b | 本人生成头像，再上传 PNG，重开仍能显示。冒用其他用户 ID 和无效图片均为 422。撤权后带旧空间编号的会话、头像请求返回 403，重新邀请后不恢复此前的管理权。 | [浏览器](panel.jsonl) · [接口](access.jsonl) |

成员目录测试不调用模型。Agent 已完成交互审阅。双窗口测试使用 1366×850 和 390×844 截图，另在 390×470 实际打开侧栏、成员弹窗并退出。首次浏览器脚本提前打开第二个窗口，留在首次设置页。调整为先完成设置再打开注册页后通过。

## 双账号执行隔离

[独立浏览器用例](isolation.py)在同一公共空间分别给两位成员发布同一简答专家，绑定相同的回环受控模型。每人发送不同的随机标记。逐项核对页面、模型输入、实时事件、最终快照、历史列表和 RustFS 检查点内容。双向检查对方的收据、任务、事件、订阅、改名、删除、续问和专家编号。先前使用他人的专家编号会误报执行池不可用。调整准入顺序后双向均为 404。[失败和复测](isolation.jsonl)包含两次完成、两笔模型请求、两个独立状态对象。分开检查运行中的增量与结束后的事件重放，后者不回传临时文本。测试中一次执行槽丢失的运行不计通过。非空待办和工作文件分别在 P1-23 和 P2-07 联测。

使用本机已准备的 AMD64 执行镜像和正式前端，在项目根目录将 `AET_WEB_DIST` 设为 `web/dist` 的绝对路径，运行 `python -B tests/P1-17/isolation.py`。

## 交互测量

使用 [P1-16 登录脚本](../P1-16/login.py) 和 [P1-07 浏览器计时](../P1-07/browser.py)。每版一个账号，并发度 1，逐轮新建上下文。点击登录后，首个显示个人空间且可退出的浏览器帧结束计时。以请求号关联 Chromium Resource Timing 和服务端响应。所有登录均为 200，重开、切换和退出也逐轮核对。

变更前 [51d5757 单独运行](baseline.jsonl) 5 轮登录交互中位 229.9 毫秒，范围 221.8 至 233.0。其后主机负载变化，采用同机同一时段交替比较。两端独立登录探针的口令派生线程 CPU 时间分别为 562.5 和 546.9 毫秒，同次 HTTP 总时间为 615.3 和 635.8 毫秒。原始单独基线的口令派生仅为 187.5 毫秒。

| 毫秒，5 轮中位数与范围 | [51d5757](login17-base.jsonl) | [39ec987](login17-candidate.jsonl) |
|---|---|---|
| 首开 | 213.8，127.6 至 423.1 | 187.0，145.7 至 232.2 |
| 登录交互 | 606.9，496.6 至 739.0 | 607.8，495.2 至 642.6 |
| 登录请求 | 555.5，460.0 至 682.1 | 568.2，457.7 至 593.3 |
| 服务端登录 | 553.8，459.0 至 680.8 | 566.7，456.8 至 592.3 |
| 重开 | 209.4，148.3 至 293.2 | 180.6，163.0 至 250.2 |

登录交互中位数相差 0.9 毫秒，小于两端各自的波动范围。退出交互中位数为 43.9 和 58.6 毫秒，超过建议的 1.2 倍。再交替 5 轮后，[主线](login17-repeat-base.jsonl)与[候选](login17-repeat-candidate.jsonl)退出中位数为 53.6 和 54.5 毫秒，范围分别为 40.0 至 99.2 和 37.3 至 77.6 毫秒。复测登录交互中位数为 551.5 和 579.3 毫秒，范围分别为 450.5 至 989.4 和 477.9 至 857.8 毫秒。未观察到持续超过 1.2 倍的回归。

## API 约定

身份返回的 `workspaces` 为当前有效空间。`managed_workspace_ids` 为本人可管理的编号。链接使用 `/?workspace=<编号>`，只提供导航，登录时将编号传给 `POST /api/v1/auth/login` 的可选字段 `workspace_id`。所有路径下的编号都使用十进制字符串。网页通过 `X-Workspace-Id` 和 `X-Expected-Principal-Id` 要求服务器核对当前窗口原有身份。

- 组织管理者可通过 `POST /spaces` 提交 `name` 并成为新空间管理员。空间管理员使用 `GET /spaces/{wid}/members`、`GET /spaces/{wid}/candidates` 查询成员及候选。普通有效成员也可读取成员列表。
- `POST /spaces/{wid}/invitations` 按已有账号的 `principal_id` 发起 24 小时邀请。`DELETE /spaces/{wid}/invitations/{pid}` 撤回。`PATCH /spaces/{wid}/members/{pid}` 指定 `role` 为 `admin` 或 `member`，同路径 `DELETE` 撤权。
- `POST /spaces/{wid}/archive` 和 `DELETE /spaces/{wid}` 均做逻辑移除，保留历史引用并停用原成员。替换公共空间需要组织及两个空间的管理权。归档时请求体传 `replacement_id`，删除时用同名查询参数。
- 浏览器本地生成头像，或读取最多 5 MB 的 PNG、JPEG、WebP 并居中裁切。`POST /auth/avatar` 的 `rgba` 为 96×96 像素的 Base64 RGBA 数据。服务端只编码固定长度的像素，原文件及其附带信息不入库。以上相对路径均以 `/api/v1` 为前缀。

## 复现

使用锁定的依赖、Chromium、Docker 和 [P1-06](../P1-06/cluster.py) 指定的本地 PostgreSQL 镜像。每次测试另选样本名。脚本退出时回收自己的数据库容器。日志保存在本项目录 `.runtime`，首行含源码、迁移、构建摘要。前端测试记录的 HEAD 是 `baaa78c`，包含当时尚未提交的页面和脚本，其摘要对应 `39ec987`。

```powershell
npm.cmd --prefix web ci --offline --no-audit --no-fund
npm.cmd --prefix web run build
python tests/P1-17/upgrade.py
python tests/P1-17/landing.py replay
python tests/P1-17/access.py access-check
python tests/P1-17/panel.py panel-check
git clone --local --shared --no-checkout . .runtime/tmp/base17
git -C .runtime/tmp/base17 checkout --detach 51d5757
npm.cmd --prefix .runtime/tmp/base17/web ci --offline --no-audit --no-fund
npm.cmd --prefix .runtime/tmp/base17/web run build
python tests/P1-17/compare.py .runtime/tmp/base17 login-check
```
