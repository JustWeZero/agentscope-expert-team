# 首次安装后分发组织预置专家

在本次安装的 Compose 目录执行。沿用启动服务时的项目名、环境文件和服务名。下文以 `docker compose` 为例。Python 和控制命令随应用镜像交付，无需宿主机安装 Python、拉取依赖或导入业务数据。

## 1　准备现场模型和信任链

使用部署方批准的内网 HTTPS 模型，确认 API 和执行进程均可解析证书域名、访问指定端口。模型应支持所选协议、流式响应和工具调用。向模型管理员取得模型标识、上下文上限、专用凭据及签发 CA。不要用个人日常令牌。

将 PEM 格式的 CA 证书链放入 `secrets/ca.pem`。在 `.env` 中将以下示例替换为真实的内网地址、模型目标编号和准入网段。不要在这里填写令牌。

```dotenv
AET_MODEL_TARGETS='[{"id":"internal","label":"内网模型","base":"https://models.example.test/v1","networks":["10.1.0.0/16"],"ca_file":"/run/secrets/ca.pem"}]'
```

执行原安装包的启动命令，使 API 和所有执行池加载相同的证书及配置。核对 `/aet/readyz` 返回 `{"ready":true}`。访问界面用受信任的内网 HTTPS 入口。只允许回环调试使用明文 HTTP。

## 2　设置所有者并发布

在仅限安装管理员读取的目录创建 `/root/onboarding.json`，文件权限设为 `0600`。在受保护的编辑器中填写以下内容。占位值必须替换，口令采用 8 至 128 位英文字母和数字，至少各一位。owner 和 invite 分别为管理员、受邀成员的不同账号标识。provider 对应上面的 id。expert 使用未被占用的专用名称。

```json
{
  "owner": {"email": "owner@example.test", "password": "<管理员口令>"},
  "model": {
    "provider": "internal",
    "model": "<现场模型标识>",
    "credential": "<模型专用凭据>",
    "protocol": "chat",
    "context_limit": 8192,
    "max_output_tokens": 512,
    "temperature": 0
  },
  "expert": "现场专家",
  "invite": "member@example.test"
}
```

```sh
umask 077
docker compose exec -T api python -m ops.onboarding install < /root/onboarding.json
```

空库时，命令通过容器内的 `/run/secrets/setup_key` 设置所有者。已初始化时，它使用现有组织管理员口令登录，不能重复设置所有者。成功后应看到 `state=published` 和模型、来源、版本、目标空间、授权、邀请编号。不要把输入文件复制进镜像、工作日志或交付包。

命令创建独立原生专家草稿，通过管理员本人验证并发布本次明确提供的专用模型，再绑定固定版本并发布专家。组织预置分发要求来源位于管理员的个人空间。命令通过 `/presets/preview` 核对依赖，带返回的指纹调用 `/presets/apply`，只向当前组织的公共空间发放该版本的执行权。没有覆盖个人空间或未来空间。

成员看到的来源为 `preset`，只能执行获授权的专家。管理员的模型、密钥和个人草稿不进入成员自己的模型目录，成员不能直接绑定该模型。若要让成员自行在公共空间创建专家并选择空间模型，请另行使用公共空间的模型接入中心。

## 3　安全交给受邀成员

```sh
docker compose cp api:/tmp/aet-member.invite /root/member.invite
chmod 600 /root/member.invite
```

通过受保护的本地方式核对文件中的 email、role、expires_at。只把 invite_token 交给指定本人。不要将邀请文件发给整个空间，也不要在终端或日志打印它。容器重建会丢失这份临时文件，签发后应及时取出。建议在成员兑换后按现场保密流程清理两处邀请文件和临时输入文件。后续恢复时从受信凭据库重新准备相同格式的输入。

成员在 `/aet/` 注册，填写指定账号、本人新口令和邀请码。邀请码限本账号、24 小时内使用一次，服务不发邮件。首次进入公共空间后选择现场专家并提问。记录会话，退出再登录后打开原会话，应可读取原答复且不新增推理。成员无需个人 API 密钥和个人模型凭据。

## 4　续装与故障处理

- 首次安装中断时，用同一管理员、专家名称和配置重跑 `install`。已完成的同一版绑定、授权和仍留在容器内的有效邀请可复用。若在模型创建后、绑定前中断，先在管理员个人模型页核对孤立版本，命令不会擅自选用现有的其他模型。成员已注册时直接登录，不再发码。
- 验证失败时请模型管理员核对凭据、证书链、模型标识、流式和工具能力。请部署方核对 DNS、端口、准入网段和所有执行池的配置。不要关闭证书校验。HTTP 错误输出中保留请求号。
- 错误 `release_revoked` 表示旧目标不可用。模型管理员检查专用模型状态，组织管理员检查该专家版本面向公共空间的授权。普通安装重跑不会恢复主动撤销的授权。
- 权限或交付演练仅在独立验证安装执行。下面的停用和撤回会影响该预置的所有使用者。每一步执行后由同一成员刷新目标列表并核对对端计数。

```sh
docker compose exec -T api python -m ops.onboarding disable-model < /root/onboarding.json
# 旧目标应被拒绝。确认新的模型凭据后恢复。
docker compose exec -T api python -m ops.onboarding restore < /root/onboarding.json
# 选择新发布版提问，确认可用，再撤回其公共空间授权。
docker compose exec -T api python -m ops.onboarding revoke < /root/onboarding.json
# 旧目标应再次被拒绝。确认公共空间授权范围后恢复。
docker compose exec -T api python -m ops.onboarding restore < /root/onboarding.json
```

停用模型后，恢复会用输入中的凭据重新验证、绑定并发布新模型和新专家版本。旧任务仍绑定原版。仅撤回空间授权时，恢复会重新预览并授权同一专家版本。两种拒绝均不应产生新任务或模型调用。命令只处理本次引导的专用专家。管理员另行修改过的草稿、其他授权和本地空间限制，请在管理页面逐一核对。
