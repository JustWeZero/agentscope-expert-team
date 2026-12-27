# P1-19 个人设置和管理权限

2026-12-28 在 Windows 开发机、PostgreSQL 15 和正式前端构建上验证 X05。使用合成账号。每条命令使用独立临时库和回环端口。

## 权限与并发

| 用例 | 结果 |
|---|---|
| X05-01 [权限矩阵](test_policy.py) | 组织角色与空间管理权分开。普通成员可读已发布目录，维护权仅限对应管理范围。组织所有者也不能读取他人配置。个人模型需要本人个人空间。 |
| X05-02 [接口及工具](permissions.jsonl) | 伪造所有者返回 422，访问他人提示词返回 404。降级事务先锁住角色行，旧管理员保存请求等待。降级提交后，旧更新、删除和工具更新均返回 403，预置内容与版本不变。个人配置仍可用。审计不含正文、邀请令牌、邮箱和密码。 |
| X05-03 [正式浏览器](web.jsonl) | 普通成员保存个人提示词。降级后[旧页面](screenshots/demoted-narrow.png)拒绝覆盖预置项，保留草稿供显式另存。两类提示词都可插入[输入框](screenshots/compose.png)。切换发送偏好后 Enter 换行，Ctrl+Enter 只受理一个任务。 |

浏览器用预置执行端记录检查提交，未触发真实模型。工具用受信服务入口复查成员和角色。P1-22 另验真实工具调用。模型连接、主机变量和 MCP 的实际管理与执行分别按 P1-20、P1-21、P1-22 验收。

## 请求耗时

[基线](baseline.jsonl)与[集成版](candidate.jsonl)各串行七轮，轮内先测普通成员拒绝，再测所有者修改注册方式，核对响应、请求号和数据库最终状态。服务端 ASGI 耗时包含本地 PostgreSQL 建连。正常请求中位数分别为 154.858 和 52.541 ms，拒绝请求为 123.995 和 49.477 ms。新增设置查询无基线，集成版中位数 61.288 ms。两次采样时开发机并行负载不同，不能据此推断提速。撤权后越权写入 0 次。

## 复现

在项目根目录使用锁定环境。每次更换运行名。

```powershell
npm.cmd --prefix web --offline run build
$tag = [guid]::NewGuid().ToString('N')
$py = '.venv/Scripts/python.exe'
& $py -B -m pytest -q tests/P1-19/test_policy.py
& $py -B tests/P1-19/permissions.py "$tag-api"
& $py -B tests/P1-19/web.py "$tag-web"
& $py -B tests/P1-19/measure.py "$tag-timing" --candidate
```
