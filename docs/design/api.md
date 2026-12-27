# P1-07 身份接口与会话

本设计先于身份路由。范围为 [X01 至 X04](../../03-Parity.md) 的首次设置、本地登录与空间选择。Web 和直连客户端共用同源 /api/v1、同一 Cookie 和同一服务端身份解析。页面无独立鉴权逻辑。任务命令和 SSE 留到 P1-08。注册、邀请、验证码、SSO、归档、授权链接和个人 API 密钥按计划后续交付。

## 状态与事务

复用 [0001](../../db/migrations/0001_initial.sql) 的 organization、principal.is_owner、workspace、membership 和 Scope 四元组。0002 只增加 local_account（组织、主体、规范邮箱、盐、口令摘要、上次空间）和 login_session（令牌摘要、组织、主体、当前空间、签发和到期时间）。两种空间指针都通过三列外键绑定本人 membership。每个浏览器独立选择，最近一次成功切换更新账号偏好。组织无名称字段，不收集组织名。身份服务用独立非表主角色，不授予业务表权限。登录会话与 conversation 分开。

匿名查询用一条 SQL 快照判定。空组织表为 required。唯一组织有所有者、本地账号、公共和所有者个人空间、对应两条成员记录为 ready。剩余组合为 recovery，仅部署方修复后重查，禁止再建或覆盖。成员停用表示撤权，仍保留结构。数据库故障返回 503，绝不推断为空库。

设置时先读状态、校验密钥和输入、派生口令。READ COMMITTED 事务取专用事务级 PostgreSQL 咨询锁再查状态。仅 required 可建组织、所有者、公共和个人空间、两条成员、本地账号及首个登录会话，初始落在公共空间。提交后才写 Cookie。第二个请求看到 ready 返回 409。保留原表唯一索引兜底。中断则整笔回滚，序列可跳号。响应丢失先查状态，ready 时直接登录。已提交的残缺状态不允许匿名修复。

## 认证与授权

- 部署方经环境变量 SETUP_KEY 配置安装密钥，建议生成 32 随机字节的 URL 安全文本。空库默认强制，缺配置或全空白时拒绝创建并提示联系部署方。仅显式设置 ALLOW_KEYLESS_SETUP=1 且未配密钥时可免密钥，限可信隔离环境。按 UTF-8 字节恒时比较。就绪后不再使用密钥。邮箱验证码固定关闭。
- 邮箱去首尾空白并小写，限常用 ASCII 地址，最长 254 字符。首次设置密码为 8 至 128 位，只允许英文字母和数字，至少各一个。登录时按原文校验，兼容已有密码。每人 16 字节随机盐，PBKDF2-HMAC-SHA256 600000 次，32 字节结果恒时比较。未知邮箱同样派生并统一拒绝。禁止在 URL、错误、日志和浏览器持久存储中写密码、密钥或原始令牌。部署入口应限制请求大小、登录和设置频率。
- 每次成功设置或登录用 32 随机字节签发不透明令牌。仅 Cookie aet_session 传输，Path=/，HttpOnly，SameSite=Strict，不设 Domain，Max-Age=43200。HTTPS 使用 Secure，明文仅限本机回环调试。服务端仅存 SHA-256 摘要，按库时钟绝对 12 小时过期，不滑续。重新登录替换本浏览器旧令牌，退出删除当前记录并清 Cookie。退出允许无效会话重试。签发时按到期索引清除过期记录，无新登录时过期记录保留但不可使用。
- POST 要求 application/json 和 X-Requested-With: aet-web，拒绝跨源 Origin，不开放跨域读取或预检授权。无 Origin 的命令行同样需要请求头。接口响应 no-store，返回 X-Request-ID。生产必须使用可信 HTTPS 入口，正确转发协议与 Host。
- 每次受保护请求由服务端解析会话，重查到期、组织、主体和有效成员。只返回本人邮箱和有效空间，所有者无跨人特权。当前空间撤权后重选有效公共空间，再选本人可用空间。登录优先有效上次空间，再按上述顺序。无空间则拒绝。显式切换必须命中本人有效成员，不对越权目标做回退。业务代码使用 app.storage.Scope，后续业务事务经 scoped 再锁定验证。忽略伪造身份头，拒收额外 JSON 字段。

## 请求和返回

所有路径相对 /api/v1。ID 用十进制字符串，避免 JavaScript 精度损失。

| 方法和路径 | 请求 JSON | 成功结果 |
|---|---|---|
| GET /system/info | 无 | 200，见下例。仅 required 时提示是否需要安装密钥 |
| POST /auth/setup | {"email":"owner@example.test","password":"<密码>","setup_key":"<密钥>"} | 201，签发会话并返回本人上下文。免密钥时省略 setup_key |
| POST /auth/login | {"email":"owner@example.test","password":"<密码>"} | 200，签发会话并返回本人上下文 |
| GET /auth/me | 无 | 200，本人上下文 |
| POST /auth/workspace | {"workspace_id":"2"} | 200，切换后的本人上下文 |
| POST /auth/logout | {} | 204，无正文 |

```json
{"setup_state":"required","setup_key_required":true,"setup_email_verification_required":false}
```

```json
{"org_id":"1","principal_id":"1","email":"owner@example.test","is_owner":true,"workspace_id":"1","workspaces":[{"workspace_id":"1","kind":"public"},{"workspace_id":"2","kind":"personal"}]}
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
