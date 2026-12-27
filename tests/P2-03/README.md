# X13 组织预置

管理员在个人空间选择一份已发布的原生专家，查看[依赖和分发范围](web/preview.png)，应用到现有空间并勾选以后新建的空间。在新空间邀请普通用户。受邀者在窄屏浏览器中[复制为本人草稿](web/copy.png)，副本没有原模型、凭据、工具授权或历史。接收方能调用预置专家，不能在模型目录中选用分发方的个人模型。

[本机 Qwen 记录](web/qwen.jsonl)使用实际 HTTP 模型、PostgreSQL、AgentScope 和 Chromium。模型账本恰有一次已完成请求，重新登录后重开会话，三加四的结果为 7。撤回分发后同版本的新任务返回 409，推理请求增量为 0。分发预览、应用、复制、撤回的服务端耗时约为 136、193、113、101 毫秒。容器和临时密钥均已删除。

[受控服务首轮](backend/onsite.jsonl)与[独立重测](backend/repeat.jsonl)覆盖撤权后提交旧预览、局部限制跨版保留、恢复同一用户访问、多条授权交叠、模型停用和主管依赖失效。4 组目标各重复 5 次，新增重复授权关系为 0。3、1、4、1 个目标首次预览加应用分别为 185、154、428、229 毫秒。初版查询规划曾使目录打开超时，限制视图展开后，空目录和受邀账号的真实请求均恢复。

在仓库根目录设置 `$env:PYTHONPATH=$PWD.Path`，离线构建 Web 后执行 `pwsh -NoProfile -File deploy/dev/start.ps1 -VerifyPresets`。受控服务另用 `uv run --frozen --offline python tests/P2-03/backend/distribution.py`。仅本地镜像和测试账号参与，不写入现有业务库。
