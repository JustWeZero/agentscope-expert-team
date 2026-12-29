# 身份与任务 API

Web 和直连客户端共用同源 /api/v1、同一服务端身份解析。页面无独立鉴权逻辑。P1-07 覆盖 [X01 至 X04](../../03-Parity.md) 的首次设置、本地登录与空间选择。P1-08 定义[任务契约](#任务契约-v1)。P1-16 用本地密码和离线邀请码建号，邮箱仅作账号名。无邮件或 SSO 接入。空间及授权链接见 [X02 与 X03](../../tests/P1-17/README.md#api-约定)。个人 API 密钥见 [X04](../../tests/P1-18/README.md#接口)。

## 状态与事务

复用 [0001](../../db/migrations/0001_initial.sql) 的 organization、principal.is_owner、workspace、membership 和 Scope 四元组。0002 只增加 local_account（组织、主体、规范邮箱、盐、口令摘要、上次空间）和 login_session（令牌摘要、组织、主体、当前空间、签发和到期时间）。两种空间指针都通过三列外键绑定本人 membership。每个浏览器独立选择，最近一次成功切换更新账号偏好。组织无名称字段，不收集组织名。身份服务用独立非表主角色，不授予业务表权限。登录会话与 conversation 分开。

匿名查询用一条 SQL 快照判定。空组织表为 required。唯一组织有所有者、本地账号、公共和所有者个人空间、对应两条成员记录为 ready。剩余组合为 recovery，仅部署方修复后重查，禁止再建或覆盖。成员停用表示撤权，仍保留结构。数据库故障返回 503，绝不推断为空库。

设置时先读状态、校验密钥和输入、派生口令。READ COMMITTED 事务取专用事务级 PostgreSQL 咨询锁再查状态。仅 required 可建组织、所有者、公共和个人空间、两条成员、本地账号及首个登录会话，初始落在公共空间。提交后才写 Cookie。第二个请求看到 ready 返回 409。保留原表唯一索引兜底。中断则整笔回滚，序列可跳号。响应丢失先查状态，ready 时直接登录。已提交的残缺状态不允许匿名修复。

## 认证与授权

- 部署方经环境变量 SETUP_KEY 配置安装密钥，建议生成 32 随机字节的 URL 安全文本。空库默认强制，缺配置或全空白时拒绝创建并提示联系部署方。仅显式设置 ALLOW_KEYLESS_SETUP=1 且未配密钥时可免密钥，限可信隔离环境。按 UTF-8 字节恒时比较。就绪后不再使用密钥。邮箱验证码固定关闭。
- 邮箱去首尾空白并小写，限常用 ASCII 地址，最长 254 字符。首次设置和注册密码为 8 至 128 位，只允许英文字母和数字，至少各一个。登录时按原文校验，兼容已有密码。每人 16 字节随机盐，PBKDF2-HMAC-SHA256 600000 次，32 字节结果恒时比较。未知邮箱同样派生并统一拒绝。禁止在 URL、错误、日志和浏览器持久存储中写密码、密钥或原始令牌。部署入口应限制请求大小、登录和设置频率。
- 每次成功设置、注册或登录用 32 随机字节签发不透明令牌。仅 Cookie aet_session 传输，Path=/，HttpOnly，SameSite=Strict，不设 Domain，Max-Age=43200。HTTPS 使用 Secure，明文仅限本机回环调试。服务端仅存 SHA-256 摘要，按库时钟绝对 12 小时过期，不滑续。重新登录替换本浏览器旧令牌，退出删除当前记录并清 Cookie。退出允许无效会话重试。签发时按到期索引清除过期记录，无新登录时过期记录保留但不可使用。
- POST 和 PATCH 要求 application/json 和 X-Requested-With: aet-web，拒绝跨源 Origin，不开放跨域读取或预检授权。无 Origin 的命令行同样需要请求头。接口响应 no-store，返回 X-Request-ID。生产必须使用可信 HTTPS 入口，正确转发协议与 Host。
- 每次受保护请求由服务端解析会话，重查到期、组织、主体和有效成员。身份查询只返回本人邮箱、有效空间和可管理空间号。成员目录另按管理范围过滤邮箱。当前空间撤权后重选有效公共空间，再选本人可用空间。密码登录依次选择仍有效的邀请、已授权链接、上次空间、公共空间和本人可用空间。无空间则拒绝。显式切换必须命中本人有效成员，不对越权目标做回退。业务代码使用 app.storage.Scope，后续业务事务经 scoped 再锁定验证。忽略伪造身份头，拒收额外 JSON 字段。

## 空间、密钥和个人设置

- 已登录页面可发送 `X-Expected-Principal-Id` 和 `X-Workspace-Id` 核对当前窗口。这两个值只能收窄服务端身份。多值或不匹配返回 403。
- `GET /auth/keys` 只列本人的元数据。`POST /auth/keys` 要求 name 与带时区的未来 expires_at，成功时一次返回 token。密钥绑定签发时的组织、主体和工作空间。管理密钥只接受登录会话。`DELETE /auth/keys/{key_id}` 撤销后返回 204。成员移除与空间归档同时撤销对应密钥，重新受邀不会使旧密钥恢复。
- `GET /settings` 返回 send_mode、manage_presets 和 prompts。`PATCH /settings` 保存 enter 或 ctrl_enter。个人偏好与提示词跟随本人账号。组织管理员可管理组织预置提示词，所有成员可读取。
- `POST /settings/prompts` 提交 scope（personal 或 preset）、name 与 body。修改时向 `PATCH /settings/prompts/{prompt_id}` 只交 name 与 body。删除使用同路径 DELETE。姓名或主体编号不能替换所有者。不可见返回 404，管理权不足返回 403，同一范围重名返回 409。预置提示词由用户显式插入草稿。

## 离线注册

按 [P1-16](../../tests/P1-16/README.md) 的约定，首次设置后可匿名查询策略。新安装默认开放，不带码创建 member。仅邀请时必须带码。邀请码绑定规范化账号和角色，按数据库时间在签发后 24 小时内有效，兑换时再次检查到期，随建号事务一次消费。原码仅签发响应提供一次，由管理员当面或通过可信离线渠道转交。邮箱格式只作账号标识。关闭注册时拒绝发码和建号，已有用户仍可登录。

策略和邀请管理校验组织角色。身份响应的 role 取 owner、admin 或 member，is_owner 仅对 owner 为真。注册不可提交角色或空间。首次设置和新注册均进入同一公共空间，每人另有本人独占的个人空间。新用户不会获得其他成员的私有资源。

侧栏显示本人有效空间的类型和完整 workspace_id。对话页顶部标出当前空间，即使未发布专家或窄屏收起侧栏也能核对。编号在同一部署内比较，不能作为授权凭据。向 /auth/workspace 提交无权进入的编号返回 403 forbidden，当前空间不变。不同账号在同一公共空间中的对话仍按本人范围隔离。

未初始化返回 409 setup_required。仅邀请缺码返回 403 invite_required，提供的码无效、过期、复用或账号不符均返回 403 invalid_invite，包括开放模式。关闭时返回 403 registration_closed，非管理员修改策略或发码返回 403 registration_forbidden，账号已占用返回 409 account_exists。失败不消费邀请码。

## 请求和返回

所有路径相对 /api/v1。ID 用十进制字符串，避免 JavaScript 精度损失。

| 方法和路径 | 请求 JSON | 成功结果 |
|---|---|---|
| GET /system/info | 无 | 200，见下例。仅 required 时提示是否需要安装密钥 |
| POST /auth/setup | {"email":"owner@example.test","password":"<密码>","setup_key":"<密钥>"} | 201，签发会话并返回本人上下文。免密钥时省略 setup_key |
| GET /auth/registration | 无，允许匿名 | 200，返回 {"mode":"open"}、{"mode":"invite_only"} 或 {"mode":"closed"} |
| PATCH /auth/registration | {"mode":"invite_only"} | 200，返回新策略。限组织所有者和管理员 |
| POST /auth/invitations | {"email":"member@example.test","role":"member"} | 201，返回 invitation_id、invite_token、email、role、issued_at 和 expires_at。仅所有者或管理员可签发，角色限 member 或 admin |
| POST /auth/register | {"email":"member@example.test","password":"<密码>","invite_token":"<邀请码>"} | 201，注册、替换旧会话并返回本人的公共空间上下文。开放模式可省略 invite_token |
| POST /auth/login | {"email":"owner@example.test","password":"<密码>"} | 200，签发会话并返回本人上下文 |
| GET /auth/me | 无 | 200，本人上下文 |
| POST /auth/workspace | {"workspace_id":"2"} | 200，切换后的本人上下文 |
| POST /auth/logout | {} | 204，无正文 |

```json
{"setup_state":"required","setup_key_required":true,"setup_email_verification_required":false}
```

```json
{"org_id":"1","principal_id":"1","email":"owner@example.test","is_owner":true,"role":"owner","workspace_id":"1","workspaces":[{"workspace_id":"1","kind":"public"},{"workspace_id":"2","kind":"personal"}]}
```

## 失败契约

```json
{"error":{"code":"invalid_credentials","message":"邮箱或密码错误，请重新输入。","request_id":"<请求号>"}}
```

| HTTP | code | 处理 |
|---|---|---|
| 401 | unauthenticated / invalid_credentials | 缺少、无效、过期或退出的会话回登录页。凭据错误不区分账号是否存在 |
| 403 | invalid_setup_key / forbidden / unsafe_request | 缺少或错误的安装密钥请向部署方确认。无权限请联系管理员。来源或请求头异常请从本站重试 |
| 409 | already_setup / setup_required / recovery | 分别进入登录、首次设置或联系部署方恢复 |
| 422 | invalid_input / invalid_password / invalid_email | 输入不合法，提示修正，禁止回显原始输入或验证堆栈 |
| 503 | setup_key_unavailable / unavailable | 联系部署方配置安装密钥，或稍后重查服务状态 |
| 404、405、500 | not_found / method_not_allowed / internal_error | 检查路径、方法，或保留请求号联系部署方 |

## 任务契约 v1

P1-08 开放直接提交一个预置专家、按根读取快照和事件页、取消及查收据。P1-09 接入[执行端握手、派发与领取](executor.md)。SSE 仍只定协议。订阅、真实执行、问题答复和补件另开由[开发计划](../../04-Development-Plan.md)中的所属任务接入。类型和样例见 [contracts/tasks](../../contracts/tasks/)。

### 调用与权限

沿用上述 Cookie、来源检查、请求号、禁止缓存和错误信封。每次请求经 `current_identity` 校验会话或显式 Bearer 密钥。显式凭证失败时不再尝试 Cookie。独立非表主角色 `aet_tasks` 用 `TASK_DATABASE_URL` 连接同一库，在 `scoped` 内按服务端 Scope 锁定成员、执行 RLS。身份角色不增权。任务角色不能读账号、签发会话或发布版本。禁止用客端指定的组织、空间、主体、绑定或模型选项参与授权。未知字段、未知查询参数均拒绝。

路径相对 `/api/v1`。正 bigint ID 和非负停止代次、游标用无前导零的十进制字符串。修订、发布版和尝试用正 int32。命令必须携带一个 `Idempotency-Key`，值为 1 至 128 个 ASCII 字母、数字或 `._:-`，区分大小写。建议用随机 UUID。不要把键放入 URL。POST 还要求 `X-Requested-With: aet-web` 和 JSON。只有下表的端点可用。

| 方法及路径 | 输入和成功响应 |
|---|---|
| POST /tasks | submit，首次与重放均 200，返回同一张收据。省略或传空值 null 的 conversation_id 创建会话。指定时只能追加到本人当前空间的现存会话 |
| GET /tasks/{root_id} | 200，快照含同一读取时点的事件水位 |
| GET /tasks/{root_id}/events | 200，按 after 升序补取，默认从 "0" 开始。limit 默认 50，范围 1 至 100 |
| POST /tasks/{root_id}/cancel | cancel，200，返回独立取消收据。只撤销该直接目标的本地执行资格 |
| GET /task-receipts?command=submit | 传原 Idempotency-Key，command 也可为 cancel。200，适用于首次响应丢失 |
| GET /task-receipts/{receipt_id} | 传 UUID，200。两种查询都只返回当前可见收据 |

提交、返回和取消示例如下。提交时显式选定版本。消息保留原文，限 1 至 32000 个 Unicode 字符，拒绝全空白及 NUL。路径中的根号也参与取消摘要。

```json
{"command":"submit","resource_id":"5","version":1,"message":"整理材料"}
```

```json
{"command":"submit","receipt_id":"682340c7-45ed-4206-9770-8815796c3844","conversation_id":"7","root_id":"12"}
```

```json
{"command":"cancel","revision_no":1,"task_id":"18","attempt_no":1,"stop_epoch":"0"}
```

### 写入、重放与取消顺序

1. 校验格式和身份。对键的 ASCII 字节取 SHA-256。按范围、命令、键摘要查原收据，必须仍关联可见的根和会话。规范输入为带默认值的完整命令对象，取消另加 root_id。按键名排序，以紧凑 JSON 和 UTF-8 编码，保留非 ASCII 原文，取 SHA-256。字段次序无关。已受理时同内容直接返回原件，换消息、目标、会话、发布版或预期版本返回 409。先查重，再判新准入和动作有效性。重放不产生新执行权。
2. 仅显式配置 `TASK_ADMISSION_OPEN=1` 才接受新任务。关闭不影响查询、重放和取消。P1-09 在同一事务内检查当前空间策略、兼容执行端的健康期限和队列容量。缺少策略按关闭处理。健康端忙时允许排队，队满拒绝。新提交锁定同范围的现存会话和未撤销的 agent 版本。按 P1-06 的约定，预置项使用本范围内的固定发布记录。P1-11 接入分发与模型校验。任务外键固定 resource_id 和 version，由不可变 resource_version 固定 content_hash 和 binding_ref。不得跟随新版或接受临时绑定。
3. 在一次事务中写入新会话或复用原会话、active 根、修订 1、唯一直接任务 ready、尝试 1、收据、task.submitted 事件及 dispatch 发件。停止代次初始为 0。没有主管节点。0003 只为既有 revision 增加 message，沿用修订的不可变性、RLS 和级联删除。历史摘要行允许无原文，不能据摘要猜测消息。收据和发件不保存正文。提交成功才响应。失败整笔回滚。收据唯一键处理并发冲突，冲突方回滚重读，仅凭可见原件判定重放。删除后 RLS 隐藏封存键，冲突也不能重建根。
4. 取消按任务、根的顺序锁定。核对根归属、当前修订、任务、尝试及停止代次。只允许活动或等待中的根及 ready、running、waiting 的直接任务。根改 cancelled，停止代次加一。任务改 cancelled 并清除租约占用，保留原执行代次供核对。关闭该尝试未消费的 dispatch，同事务写 task.cancelled、cancel 发件和收据。取消发生在通知前，不推断外部操作已撤销。另键重复或旧动作返回 409。同键同内容仍返回取消原件。
5. 已删除会话、无权对象、不可见或已封存收据统一返回 404。查询和命令都不能凭旧号恢复内容。RLS 隐藏了封存行。若新命令将因准入关闭、版本撤销或动作过期被拒绝，在必定回滚的保存点内用唯一键尝试插入空收据。键可用才返回该业务错误。若键已占用，重读可见原件，不可见仍返回 404。撤销发布授权后本人仍可看原任务、查原收据或取消，禁止新受理及执行。撤销成员资格后按身份规则重选空间或拒绝，不能继续读写原范围。

### 快照和事件游标

快照用单条查询获取当前修订、直接任务、绑定、尝试及该根全部已提交事件的最大号。水位为 "0" 表示尚无事件。状态沿用 [0001](../../db/migrations/0001_initial.sql) 的 root_task 和 task。binding_ref 仅为不含密钥的不可变版本引用。每次操作仍须服务端重新鉴权。

```json
{
  "conversation_id":"7","root_id":"12","revision_no":1,"stop_epoch":"0",
  "state":"active","message":"整理材料","cursor":"41",
  "task":{"task_id":"18","attempt_no":1,"state":"ready","resource_id":"5","version":1,"binding_ref":"eeb0c157-d826-4fa2-a51a-275d684328f1"},
  "blocked":null,"allowed_actions":[{"command":"cancel","revision_no":1,"task_id":"18","attempt_no":1,"stop_epoch":"0"}],
  "verification":[],"questions":[]
}
```

- blocked 为 null 或 {code, reason, responsible, next_step}。在途版本撤销为 release_revoked，预置资源管理员处理，提示联系管理员并选择可用版本。终态无取消动作。allowed_actions 只列当前可提交的动作，正文和新幂等键由用户提供。过期动作必须刷新。
- verification 各项含 operation_id、observation、tracking、queryable、可空的非敏感 query_ref、marked_at 和 observed_at、responsible、next_step。登记时间不证明已发出。无证据的结果保持未知，提示按原号核实，禁止重提。不得暴露凭据、内部推理或请求体。P1-08 无外部操作，返回空数组。
- questions 各项含定向键 {root_id, revision_no, task_id, attempt_no, question_id, wait_version}、接收人 recipient_id、问题 text。组织、空间、接收主体来自认证上下文，不能在命令覆盖。用户问题无截止时间，与外部作业期限独立。P1-08 无待办，返回空数组。后续部分交付扩展 failed、partial、unmet_requirements、final_result_ref，每项缺口列原因、下一步及可用版本。

```json
{"root_id":"12","events":[{"event_id":"48","task_id":"18","attempt_no":1,"kind":"task.cancelled","occurred_at":"2026-12-27T04:00:00Z"}],"cursor":"48","watermark":"48","has_more":false}
```

事件页先核对根可见性。非零 after 必须属于该根，越界、跨根或记录已缺失返回 409 cursor_invalid。单条查询固定 watermark 并取 after 之后的事件，最多多取一条判 has_more。cursor 为本页最后一项，空页沿用 after。读者只能推进到已应用项。事件号跨根共享且回滚跳号，禁止按整数相邻推断丢失。同一根的写者必须先锁根再生成事件号，避免按分配顺序跳过迟提交。新根受理前不可见。

### P1-14 预置专家与结果

`GET /conversations` 返回当前身份在所选空间可用的预置专家及最近 40 个会话，按最后一轮排序，标题取首问的前 80 个字符。提交时省略 conversation_id 新建会话，续问传回原值。同一绑定会话拒绝并发提交或更换专家版本。每轮有独立的 root_id、收据和取消命令。快照返回当前轮及按顺序排列的 history。只把同范围、同会话、同专家版本的已完成问答传给模型。只有本代正在运行、租约有效且绑定可用的任务才能读取进度。收到终态后重读快照，完成时只显示 answer，取消和失败清除暂态正文。流中 expert.delta 的 delta 字段只携带新增文本。

effort 可取 default、off、low、medium、high。默认值保留原请求和收据摘要。自 0013 起，stats 中 elapsed_ms 为本轮各次已结束模型请求耗时之和，含摘要和前代请求，排除确认未发出的凭据失败。input_tokens、output_tokens 按请求汇总供应商报告值，存在缺报时为 null。平均值使用 elapsed_ms 除以非零的 output_tokens，包含首字等待和思考。

`PATCH /conversations/{conversation_id}` 的 title 经去除首尾空白后保存，提交内容最长 80 字。未改名时取首问前 80 字。`DELETE /conversations/{conversation_id}` 移除当前登录范围内整个会话，封存去重键并使执行资格失效。均要求同源写入头，成功返回 204。跨空间、已删除或不存在均为 404。

快照 context 返回 limit、used、cumulative、partial、compressions 和 compressing。used 只取最近一次成功答复的 final_request_id 对应用量，旧答复缺证明时为 null，cumulative 跨轮累计包含压缩请求的已知用量，partial 表示存在缺报。未知值用 null。只有随答复一起提交的摘要才计入 compressions。context.compacting 与 context.compacted 事件指示压缩阶段，事件不含摘要正文。

写命令在发送前将命令种类和幂等键保存在标签页内，按用户与空间区分。失联后重开先查收据，绝不重发原命令。禁用会话存储时只能在当前页面查询。标签页获得焦点和定时检查身份时清除失权内容。活动订阅还逐批复核。

### P1-15b 工具进度

当前任务及历史轮次的 `activity` 都按事件游标排序。执行中展开，终态允许收起或重新展开。历史轮次默认收起。最终正文独立展示，只取 `task.done` 的 `answer`。页面保留调用开始和封存两条记录，多次调用不能互相覆盖。长结果在独立区域内滚动。

| 活动 | 面向用户的字段 |
|---|---|
| `step.completed` | 取已提交模型检查点的 `step_no` 和 `purpose`，区分首次推理、摘要与续答。产生工具请求时附工具名。无工具任务不创建工具过程 |
| `expert.intermediate` | 仅此类活动使用 `delta` 显示中间说明 |
| `tool.started` | 工具名与执行步骤。收到已提交的查询投影后可展示字段名 |
| `tool.finished` | 只在保存后显示授权的 `tool.value`、`field`、`elapsed_ms` 或 `error`。错误和未开放展示的结果分别提示，继续等待模型续答 |

快照和事件流复用同一权限视图。记录中不附原始参数、内部回执、调用 ID 或对象键。任务历史的显示数据不进入下一轮推理或摘要。旧任务缺展示值时不会重查数据源。

同一尝试由新租约接管时，已在运行的页面收到新的 `task.started` 后重读快照。旧租约的临时正文和思考片段失效。已封存的模型步骤、工具说明和完整查询仍按原事件号展示，历史轮次遵循同一规则。读取时复核当前成员资格、发布状态和工具授权，不从旧页面缓存恢复结果。

`task.waiting` 触发重读，等待中的根和任务均为 `waiting`。本轮用于查询结果待核实，可取消，不允许继续提交或自动重发。拒绝用 `tool_denied`，超窗用 `context_full`。预算耗尽时 `blocked.code=budget_exhausted`，快照额外提供 `budget.step_no`、`remaining_steps` 和 `remaining_ms`。其他情况 budget 为 null。

### SSE v1 协议

已提供 GET /tasks/{root_id}/stream。GET /conversations/{conversation_id}/stream 仍预留。单次运行和会话分别使用本流快照的游标，会话写者须在分配事件号前按会话串行确定顺序。历史回放另设固定上界和游标。流使用 text/event-stream、no-store。客户端从快照的 after 开始。重连优先使用已应用的 Last-Event-ID，先分页补取到水位，再接续新事件。通知只唤醒读取。心跳用注释行，不推进游标。

```text
id: 48
event: task
data: {"v":1,"root_id":"12","event_id":"48","previous":"41","task_id":"18","attempt_no":1,"kind":"task.cancelled","occurred_at":"2026-12-27T04:00:00Z"}

```

客户端按流和事件号去重，previous 须与本地已应用游标相等。遇乱序先补取，无法衔接或保留期缺口则重载快照。建立前按 REST 返回错误。每批发送前重查会话、原范围与权限。已开流发生缺口发 `event: reset` 和 `data: {"v":1,"code":"cursor_invalid"}` 后关闭。失权、换空间、过期或删除发同格式 access_lost，不带正文、ID 和新游标，立即关闭。客户端清除该范围的缓存和订阅，重新鉴权。网络中断后正式页面按 0.8 秒至 8 秒退避重读快照，从新水位重新订阅。只重试读操作。

### 执行消息 v1

发件键复用 (scope_id, task_id, attempt_no, action, action_version)。action 为 dispatch 或 cancel，action_version 取 `v1:<revision_no>:<stop_epoch>`，前者取受理时的代次，后者取递增后的代次。event_id 必须指向同一尝试的触发事件。接收端按键去重。消息只含引用。凭据和用户原文不随通知传播。执行及 SSE 的 v 必须是 JSON 整数 1，布尔值和浮点数均拒绝。

```json
{"v":1,"scope_id":"3","root_id":"12","revision_no":1,"task_id":"18","attempt_no":1,"stop_epoch":"0","event_id":"41","action":"dispatch","action_version":"v1:1:0","resource_id":"5","version":1,"binding_ref":"eeb0c157-d826-4fa2-a51a-275d684328f1"}
```

通知不授予执行权。消费前重读原发件、尝试、根、修订、代次、版本、绑定及现行授权。未知主版本或动作版本不兼容时拒绝领取。[执行端回传](executor.md#私有协议-v1)需另带 holder 和 lease_epoch，不能凭通知直接提交。P1-09 的事件页分开呈现 task.transmitted、task.claimed、task.started 及终态。每次接管重新记录本代时序。P1-13 接入推理。

### 预留命令与失败语义

以下两条 v1 命令仅供契约验证，不注册业务路由。各有独立的 command 和键空间，均按完整命令规范化。不得把无效或过期输入降级成 submit。

```json
{"command":"reply","root_id":"12","revision_no":1,"task_id":"18","attempt_no":1,"question_id":"23","wait_version":2,"answer":"使用今天的材料"}
```

```json
{"command":"reopen","conversation_id":"7","source_root_id":"12","source_revision_no":1,"resource_id":"5","version":2,"message":"补交材料","sources":[{"artifact_id":"9","version":3,"task_id":"18","attempt_no":1}]}
```

- reply 预留 POST /tasks/{root_id}/replies。路径和正文的根须一致。校验原空间、接收主体、完整问题键和有效等待。每个问题最多答复一次，回复只续原尝试和修订。同键同答案重放，换答案、另键重复答复或问题已失效返回 409。改目标、取消、删除和撤权使旧动作失效。
- reopen 预留 POST /tasks/{root_id}/reopen。路径对应来源根。新键、已结束来源、原会话和显式选择的版本缺一不可。逐项复核来源与权限，全部有效才另建新根。重放返回同一新根，换选择或材料返回 409。保留原终态，不继承租约、问题、凭据或未决写入。

任务沿用身份错误格式。示例为同键换内容的返回。

```json
{"error":{"code":"idempotency_conflict","message":"消息键已用于其他内容，请核对原收据。","request_id":"a11b22"}}
```

| HTTP | code | 处理 |
|---|---|---|
| 401、403 | unauthenticated、forbidden、unsafe_request | 重新登录、联系空间管理员或从本站重试。清理失权缓存 |
| 404 | not_found | 目标、会话、发布记录或收据不可访问。检查当前空间，不泄露其他主体数据 |
| 409 | idempotency_conflict、stale_action、cursor_invalid | 分别查原收据、刷新动作、重载快照。禁止自动改键新建 |
| 409 | admission_closed、release_revoked | 联系部署方恢复准入，或由预置资源管理员检查版本。原收据、查询和取消仍可用 |
| 422 | invalid_input | 修正命令、键、版本或参数。拒绝模型覆盖、额外身份字段及混入的定向回复 |
| 503 | unavailable | 配置或事务故障。若不确定是否提交，恢复后先查收据，再用原键重试 |
| 429、503 | queue_full、executor_unavailable | 队满请稍后再试。没有健康兼容端时请联系部署方检查执行池。保留查询、已受理重放和取消 |

## P1-11、P1-12 的内部事件

事件页沿用原有类型和游标。step.completed 仅表示指定尝试的一份步骤清单已经提交，不能显示为 task.done。step.next 是仅供受信服务消费的内部发件，动作版本由 v1、子调用路径和下一步序号以冒号连接，事件号指向原步骤。它不进入 dispatch/cancel 的执行消息解析器。只有已启动且有权的执行者核验上一步后才能登记下一步。通知丢失仍能从清单和发件判断持久状态。

模型请求记录、配置引用、凭据代理、外部操作核实和对象键均无公共路由。模型用量为空表示供应商未给出可信数据。任务命令的幂等收据、模型请求号和外部副作用回执不得互换。[模型契约](../../contracts/models/README.md)与[检查点设计](checkpoints.md)定义了后续接入边界。

## P1-14 思考过程

Chat Completions 的 `reasoning` 与 `reasoning_content` 可携带思考文本。同帧内容相同只处理一次，冲突时中止。关闭思考和生成压缩摘要时不发布思考文本。客户端按游标和尝试将 `expert.reasoning` 与正文 `expert.delta` 分别拼接，只按纯文本显示。任务快照和历史轮次的 `reasoning` 可为空。取消或失败后清除未发布的显示内容。

## 多步任务的快照和事件

以下是多步执行的[任务契约](../../contracts/tasks/__init__.py)。对繁忙会话再次普通提交仍可能收到 `409 conversation_busy`。更新快照查询、事件服务与页面时须同步检查兼容性。

- P1-15 将暂态正文和思考按尝试、子路径、步骤分开。带有调用的正文只能作为中间说明，开始下一次推理时不能把旧增量拼进答复。`answer` 只取平台已提交的最终结果。窗口占用与累计用量按[请求用途](database.md#请求步骤与用量)分别计算。
- P1-22 把每项结果分为模型可读片段、用户可见详情、机器可读结果引用和错误状态。模型获得截断标记、版本及可读范围，可请求指定尾段。用户只能看到已授权的说明与引用。错误不得按成功文本展示。事件不携带原始参数、原始回执、敏感字段或对象键。
- P1-23 在同一水位返回按调用分组的进度、等待原因、可用动作及错误。工具开始、增量、结束带任务、尝试、子路径、步骤、调用 ID、原序号和事件序号。等待与恢复另带等待版本。按步骤和调用区分同名工具，按事件游标补取。收到工具结束仍保留运行态，只有平台终态事件触发最终快照。重连后用快照替换旧视图，拒绝旧尝试和取消后的迟到增量。P2-11 的任务卡使用相同规则。

### 个人智能体、分发与试跑

| 请求 | 行为 |
|---|---|
| `GET /agents`、`POST /agents` | 浏览当前身份可用的依赖与定义，按幂等键创建个人草稿。创建返回 201、编号和 Location |
| `GET /agents/{id}/draft`、同路径 `PUT` | 获取内容和强 ETag。保存须回送 If-Match。缺失返回 428，版本过期返回 412，客户端保留本地输入 |
| `POST /agents/{id}/preview` | 校验修订并组装提示词，不调用工具或模型 |
| `GET /agents/{id}/releases`、同路径 `POST` | 查看版本，或带名称和 If-Match 发布一次。发布后草稿修订递增。对已有版本追加 `/{version}/restore` 或 `/{version}/disable` 分别还原到新修订或停用版本 |
| `GET /presets` | 只返回当前身份可用的来源、接收项与管理信息。应用前用 `POST /presets/preview` 获取范围和依赖指纹，`POST /presets/apply` 重查。复制只创建待补齐绑定的草稿 |
| `POST /trials/plan` | 以已保存的原生草稿修订、模式、消息及可选试跑编号核对权限，返回 201、授权有效期、外发字段和计划编号 |
| `POST /trials`、`POST /trials/{id}/continue` | 用计划编号、原消息和幂等键启动或继续。提交时再核对依赖。获取详情、事件、补答、停止和清空都在试跑编号下，清空只隐藏显示 |

发布与试跑有独立的冻结绑定。授权撤回后仍校验旧版的实际可用性。[版本与并发](../../tests/P2-02/README.md)、[组织预置](../../tests/P2-03/README.md)、[模拟与真实试跑](../../tests/P2-04/README.md)分别给出操作、隔离和验证记录。

### 正式提交与版本化附件

1. `GET /chat/targets` 返回可用发布版、入口类型、默认主管、权限和图像能力。选择 `chat`、`supervisor`、`mention` 或 `once`。点名和单次运行首次提交时省略会话编号。切换目标须新开会话。
2. 每件附件用 `POST /chat/attachments` 提交目标资源号和版本、文件名、MIME 与原始字节的 Base64。第一次返回 `draft_id`，同一批后续上传要沿用。草稿 24 小时有效，单件上限 4 MiB，文本另限一百万字符。一次提交最多选择 8 个文件版本。
3. `POST /chat/preview` 核对目标、入口、会话及可选的草稿和文件版本列表，返回权限摘要与 `fingerprint`。普通首轮无附件、无写入和额外接收方时可复用目标列表附带的指纹。发起 `POST /tasks` 时连同选择内容、消息和幂等键一起提交。服务端重新核对权限。换目标、换附件或篡改版本不能复用原键。请求不得指定模型或图像能力。见[浏览器操作](../../tests/P2-05/web/README.md)及[两种模型接口](../../tests/P2-05/images/README.md)。
4. `GET /files` 支持按 `root_id` 筛选。读取 `/files/{root_id}/{file_id}` 查看版本、生产者与接收方。追加 `/{version}/preview` 可读最多 64 KiB 的 UTF-8 文本及 `X-Truncated` 标记，追加 `/{version}/download` 下载原件。每次重新授权。
5. 在根下新建文件，更新须提交 `expected_version`。并行分歧时返回 409 和已保存的冲突版本号。客户端以最新版为基础，合并后附 `merge_version` 再发布。[单文件删除保留历史](../../tests/P2-07/web/README.md)，整会话删除会将对象加入回收队列。数据库提交后才删除对象。存储暂不可用时，下次同身份上传或删除会继续回收。

### 在途输入与重试

P2-06、P2-09 分开受理在途引导和排队追问。两者均绑定身份、空间、原目标、修订和幂等键。引导还绑定当前任务和尝试，按输入水位去重。追问返回排队收据，收尾后可用原键查到唯一新根或未受理原因。压缩期间追加的输入留在水位之后。改目标、取消和删除关闭相应动作，不能自动改成新消息。

P3-03 的普通新目标独立受理。P3-07 的定向补答沿用完整问题键，工具通知无法代答。停止生成、取消分支和停止全部必须明确作用范围，不撤销已发写入。快照和 Web 同时展示可否安全重试、原因、剩余次数和时限。技术重试只对尚未结束、绑定有效且可证明安全的失败开放，保留修订和累计预算，新增尝试。结果未知只给核实途径，绑定永久失效则提示维护者及另开入口。

## 空间目录接口

[三个中心](../../02-Design.md#工作空间共享的三个中心)按 P1-25、P2-14、P4-10 逐步接入。模型和智能体定义已可使用。连接中心在 P4 接入。服务端从认证上下文确定当前组织、空间和主体，不接受请求体指定其他所有者。Web 和业务 API 共用授权判定。

| 路径 | 可见内容和使用方式 |
|---|---|
| `/space-models` | 已发布的模型版本、供应商、协议、能力和可用状态。供主管及原生专家配置时引用 |
| `/workspace/agent-connections` | 连接版本、外部协议、服务身份说明、技能或操作、模态、发送范围和核实能力。供外部专家绑定 |
| `/workspace/agent-definitions` | 已发布的主管、原生或外部专家版本、职责、限制、依赖可用性及允许动作。供点名和候选选择 |

- 有效成员用 `GET` 列表和指定版本，按名称、种类和状态筛选。成员响应不含草稿、凭据、内部连接配置或其他成员的使用记录。切换工作空间时清空旧选择，旧空间的列表、详情与动作不得复用。
- 只有当前空间管理员可创建或修改共享资源。用 `POST` 创建，更新草稿须带 `If-Match`。验证连接、试跑共享草稿、查看影响、发布、停用和删除也须管理权限。管理响应也不回显凭据。管理写入带幂等键并记录审计。验证报告须匹配当前草稿和凭据版本。
- 个人和空间草稿均以来源、资源号、版本引用允许的依赖。外部连接还须指定能力。提交任务只引用智能体发布版。平台在受理前解析并锁定[成员引用](database.md#空间资源和成员引用)，拒绝临时模型、目标地址或凭据覆盖。
- 跨空间、不可见或已退出返回 `404`。普通成员管理共享项返回 `403`。旧草稿版本返回 `412`。重检失效、依赖停用或带引用删除返回 `409`，给出维护方和下一步。仍有成员资格的用户可查本人历史、收据及取消在途任务。

管理员通过 `/workspace/agent-definitions` 创建原生专家和主管。`/{id}/draft` 的 GET 返回 ETag，PUT 携带 If-Match。创建、更新、命名发布、还原和停用使用幂等键。版本记录的 `impact` 列出引用该版的空间主管与个人引用数量。普通成员只能查看共享发布摘要，不能读管理员提示词和试跑结果。成员点名时采用 `/chat/targets` 返回的本人资源号和版本。默认主管依赖失效时，`default_unavailable` 提示显式选择其他版本。

## 实例、消息和个人数据

所有路径相对 `/api/v1`。任务根、实例、文件、事件等编号用十进制字符串传输。每次访问均限定在登录主体当前的空间，不能用旧链接越过撤权。

| 调用 | 行为 |
|---|---|
| `GET /conversations/{id}/instances?resource_id=…&version=…` | 返回当前会话、角色和版本的实例。提交时可选择自动匹配、新建或指定实例。占用中的实例不可同时复用 |
| `POST /tasks/{root}/guides`、`POST /tasks/{root}/follow-ups` | 固定任务、修订、尝试和停止代次。引导在原任务消费，追问在原任务成功收尾后另建根。消息键用于查回原收据 |
| `GET /task-message-targets`、`GET /task-messages` | 查看本人的可投递地址和收件箱。按实例和来源事件去重，正文不复制成果 |
| `/tasks/{root}/message-subscriptions`、`POST /tasks/{root}/messages` | 读取或更新订阅。支持发布、定向请求和按投递号回复。已读使用 `POST /task-messages/{delivery}/read`，不触发跟进 |
| `GET /tasks/{root}/results` | 每个成果由原始事件和版本标识。4 KiB 以内可内联，正文和下载分别在 `/{artifact}/{version}/content` 与 `/{artifact}/{version}/download`。原有工具分段引用仍按工具结果号查询 |
| `GET /files?root_id=…`、`/files/{root}/{file}` | 查询工作文件和版本记录。按固定版预览或下载。旧版写冲突返回 409 并保留修改。单文件删除留史，整会话删除回收对象 |
| `GET /tasks/{root}/memory/access` | 当前角色的记忆读写与实例历史权限。记忆可跨本人同角色的实例检索，实例历史只能按原实例读取 |
| `GET /tasks/{root}/memory`、`POST /tasks/{root}/memory` | 用 q、after、limit 搜索。写入携带消息键、key 和 expected_version，新建时版本为零。保存 value 或引用来源 artifact_id 与 version，更新正文不能解除来源限制 |
| `GET /tasks/{root}/memory/history` | 按事件倒序返回已交付问答。下一页传 before。记忆与历史每页最多 50 条 |
| `GET /tasks/{root}/graph` | 返回同会话有权查看的任务、尝试、依赖、委派、投递及最近 100 条可见事件。工具调用按尝试和调用编号关联 |
| `POST /tasks/{root}/graph/stop` | 携带消息键、task_id、revision_no、attempt_no、stop_epoch 和 scope。attempt 停一次尝试，branch 沿委派关系取消，all 只停止所选根的活动任务 |
| `GET /tasks/{root}/replay` | 首次读取固定 upper，续页带原 upper 与 after。limit 默认 50，上限 100。实时新增事件在重新打开回放后可见 |
| `GET /tasks/{root}/replay/frame` | 指定 upper 与 at 重建当时的文件、成果和候选。每次重查访问权限，不补执行历史动作 |
| `GET /usage` | account 为 formal 或 trial。可按本人的 root_id 筛选。每页 25 组。实报、估算和缺报分列，缓存与推理分项不再加到总量 |
| `GET /usage/shared`、`GET /usage/shared/requests` | 当前空间管理员按共享模型资源号和版本汇总及对账。可限定供应商请求号。无会话、任务正文、提示词和凭据 |

这些接口的权限边界、事件顺序和恢复示例见[任务消息](../../tests/P2-09/server/README.md)、[个人记忆与分账](../../tests/P2-10/README.md)和[任务关系图](../../tests/P2-11/web/README.md)。

## 主管团队约束

个人及空间主管的草稿内容可携带 `team`。新建时默认 `mode=autonomous`。旧发布版未携带此字段时只读汇总，不自动升级。设置 `summary_only` 时不接受步骤或共同条件。

- `budget` 的 parallel、depth 固定为 4、1。仅主管可向直属专家派工。per_expert、retries、queue_seconds 默认分别为 8、3、900。旧定义中的 attempt_seconds、active_seconds 和专家 limits.timeout_seconds 均不再生效。执行步数和主动时间不设上限。
- `common_conditions` 列出分支必须一致的输入字段名。比较时保留标量类型，缺值、空字符串和非标量不算条件成立。
- `steps` 为空时在已选候选中分配。显式指定步骤时按 key 唯一识别。candidate 必须是 candidates 中已发布的精确引用。required 默认开启，depends_on 只能引用已有步骤，拒绝循环。
- 每步的 read_only 只能收紧权限。allowed_tools 省略或 null 表示继承，空数组表示全部禁止。input_fields、output_fields 和 required_files 规定必需输入、输出和文件，每个文件用 name 和 must_contain 列出名称与必含文本。
- 发布记录的 unavailable_steps 显示现有候选版本或工具授权缺口。保存新稿不会修改旧发布快照。委派及交付校验均以发布时的上限和当前可用范围为准。
