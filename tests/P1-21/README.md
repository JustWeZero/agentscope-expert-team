# P1-21 运行变量

个人变量属于当前成员和空间。平台管理员可维护预置变量。录入或轮换时填写目标空间和完整主机名，只有明确授权的主机可以取值。页面只展示名称、版本和授权范围。删除个人变量前，核对预置项是否有当前空间及主机的显式授权。

服务端使用[凭据加密密钥](../P1-20/README.md#部署)。迁移后重放身份服务和执行服务各自的授权脚本。占位符只在原任务、原租约、原调用和已授权主机内有效。兑换时再次核对变量版本和成员身份。重放同一有效调用可以取回原占位符。轮换、撤销主机授权或移除成员后，旧占位符不再生效。

## 复测

从根目录使用锁定的 Python、Chromium、本地数据库及 AMD64 沙箱镜像。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $PWD.Path
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe -B tests/P1-21/upgrade.py
.venv/Scripts/python.exe -B tests/P1-21/variables.py
.venv/Scripts/python.exe -B tests/P1-21/web.py
.venv/Scripts/python.exe -B tests/P1-21/isolation.py
```

## 结果

- 从 0023 升级至 0024 保留注册后的偏好、提示词和审计行，重跑迁移没有新增动作。[实际租约](variables.jsonl)下五次取值中位数为 31.04 ms。轮换及撤权后成功兑换均为零。局部覆盖、删除后受限回落、其他账号、其他空间和成员撤销均已验证。
- [浏览器记录](web.jsonl)使用两个独立 Chromium 上下文，测试管理员和普通用户的写入、轮换、撤权与删除。测试期间仅操作合成凭据。
- 两个独立离线容器使用相同文件路径，各自只读到自己的内容。检查容器配置，宿主密钥与测试变量均未传入。首次集成复测在第二个容器启动时，第一个测试容器的四秒租约到期。测试驱动增加保活，不改变产品租约。64 KiB 文件重建五次中位数从[基线](baseline.jsonl)的 1632 ms 到[复测](isolation.jsonl)的 1656 ms。并行冷启动时另测到 3269 ms，保留[高负载记录](busy.jsonl)。不据此推算生产吞吐量。
- 真实 MCP 取值在 P1-22 联测。子委派不继承变量在 P3 复测。
