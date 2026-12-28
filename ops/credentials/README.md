# 管理 MCP 凭据

使用运维身份运行 `python -m ops.credentials`。部署方须预置以下配置。

- `DATABASE_URL` 指向已完成迁移 0067 和首次设置的库。角色需要读取 `pg_control_system()` 并具备凭据管理权限。应用身份和执行端角色不能执行轮换。
- `AET_MASTER_KEY` 沿用部署密钥。缺失或不匹配时停止操作。不要把真实值写入命令行、版本库、测试或日志。
- `AET_MCP_ENDPOINTS` 是逗号分隔的精确 HTTP 回环地址清单。例如 `http://127.0.0.1:8765/mcp`。仅限本机测试。
- 内网 HTTPS 目标登记在 `AET_MCP_TARGETS`。使用规范化的完整地址，含路径。每个地址只登记一次。证书摘要取服务端叶证书 DER 的 SHA-256 小写十六进制。私有 CA 文件须来自部署方。未配置私有 CA 时使用系统信任链。

```json
[
  {
    "endpoint": "https://warehouse.internal:8443/mcp",
    "networks": ["10.50.1.0/24"],
    "certificate_sha256": "<64 位十六进制摘要>",
    "ca_file": "C:/certs/warehouse-ca.pem"
  }
]
```

`AET_MCP_NETWORK_MODE` 默认为 `offline`。完全离线部署保持该设置。只有回环、RFC 1918 和 IPv6 唯一本地地址可用，公网例外清单无效。审核表 03 仍在待审。仅当部署方准许受控出口时，`controlled` 模式才允许独立声明的公网 HTTPS 目标。该目标须同时标记 `"public":true`、位于 `AET_MCP_PUBLIC_ENDPOINTS` 的精确地址清单并符合指定地址范围。这个清单以逗号分隔。

所有 DNS 结果都须符合目标类型和范围。发送时固定已检查的地址，保留原主机名并核验证书和指纹。拒绝重定向。检测和调用不读取系统代理。变更地址、CA 或叶证书后重新绑定并检测。服务须在通过认证的响应中返回稳定的 `MCP-Subject` 头。该值只能用于核实远端主体。网关须在每次业务调用前按当前成员另行授权。

## 创建和轮换

1. 在受信环境运行 `python -m ops.credentials inspect`。独立核对目标库标识里的集群、库名、OID 和组织。把已核对的标识保存在非敏感运维记录。不要每次用实时查询结果自动填充预期值。
2. 在受保护的终端运行下列命令。将示例值换成目标库、成员范围和已批准的地址。在提示符输入凭据。无终端的自动化可用 `--stdin` 从受保护的非终端管道接收一行，禁止将凭据写入 shell 历史。空间管理员管理空间凭据时，所有命令除 `inspect` 外都加 `--shared`。

```powershell
python -m ops.credentials create --database $ExpectedDatabase --scope 2 --endpoint $Endpoint
```

3. 记下返回的凭据编号与版本。保存只写入密文，不授予业务权限。用原检测确认的主体和端点指纹执行只读核实。

```powershell
python -m ops.credentials verify --database $ExpectedDatabase --scope 2 --endpoint $Endpoint --credential 1 --version 1 --subject $Subject --fingerprint $Fingerprint
```

4. 在旧凭据仍有效时启动轮换。输入新凭据。命令分别核对旧、新凭据对应的主体，在新凭据下读取工具清单。检查失败或事务回滚时保留原版本。成功后旧版本立即失效。重新绑定并检测新版本，原操作引用不变。

```powershell
python -m ops.credentials rotate --database $ExpectedDatabase --scope 2 --endpoint $Endpoint --credential 1 --version 1 --subject $Subject
```

5. 失败时核对退出码、目标库、角色和证书。若旧凭据已到期，不能用此命令证明原主体。由原所有者或本空间管理员在原服务核实并重新检测。不要重新提交结果未知的业务操作。
