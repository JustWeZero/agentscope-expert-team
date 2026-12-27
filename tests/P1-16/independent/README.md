# 注册并发独立复核

测试用隔离的 PostgreSQL 和正式认证接口。合成账号通过回环连接访问。数据库锁用于确认两次请求均已进入事务，移除锁后检查 HTTP 状态、会话和存储结果。[脱敏观测](evidence.jsonl)只保留请求号、状态及计数。

原 `d74b778` 中，同会话注册和关闭注册并发时，注册返回 201，关闭返回 503。PostgreSQL 记录 `40P01`。修复 `03d46af` 后，注册先行时会替换该会话，随后关闭请求返回 401。关闭先行时注册返回 403，邀请码保持未消费，已有成员仍可登录。

两个请求使用同一个邀请码时，只有一个请求建号，另一个收到 403。使用两个绑定同一账号名的邀请码时，另一个请求收到 409。两组都只新增一个账号、一个 Personal 和两个成员关系。新成员无法进入所有者的 Personal，也无法修改注册策略。

迁移 0019 后，新安装默认开放注册，访客能注册为普通成员。分别将三个 0018 组织升级，关闭、仅邀请和开放策略保持各自的原值。旧所有者和成员会话都继续有效，成员仍可凭密码重新登录。重复迁移没有待执行变更。

在审核工作树根目录设置下列环境变量。测试使用已有的 PostgreSQL 镜像和本地前端构建目录。

```powershell
$env:TMP = Join-Path $PWD '.runtime/tmp'
$env:TEMP = $env:TMP
$env:AET_WEB_DIST = Join-Path $PWD '.runtime/web-dist'
$env:PYTHONDONTWRITEBYTECODE = '1'
$null = New-Item -ItemType Directory -Force $env:TMP
& 'C:/work/project/agentscope-expert-team/.venv/Scripts/python.exe' -X utf8 tests/P1-16/independent/races.py
& 'C:/work/project/agentscope-expert-team/.venv/Scripts/python.exe' -X utf8 tests/P1-16/independent/policy_upgrade.py
```

完整运行记录保存在 `tests/P1-16/.runtime/independent-races-*.jsonl`。每次执行使用新的数据库和日志文件。
