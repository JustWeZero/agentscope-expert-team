# 在离线 Compose 安装中分批升级和回退

先在隔离环境用备份副本演练。保留旧版的全部镜像、配置和密钥。以下命令在安装目录执行，沿用原 Compose 项目名。示例中的空间号、主管发布号和备份路径请换成本次实际值。

## 升级到 0091 前核对模型接收方

0091 为部署预置的模型版本保存公开服务名称。升级时使用同一版本的前端、API 和初始化程序。下文的 `init` 会安装迁移并更新访问授权。自行管理数据库时，同步应用 `db/identity_grants.sql` 和 `db/task_grants.sql`，保留按成员范围读取 `model_disclosure` 的限制。

原有部署预置的签名不能还原服务名称。重新开放准入前，以普通成员身份分别检查预置和引用该模型的个人专家。若提示“无法确认模型接收方”，请用已核实的路由重新发布部署预置，让受影响的专家绑定新版本。不要根据专家名称猜测接收方或改写历史记录。选择一份合成 TXT，核对目标卡片与发送确认页上的服务名、文件名和版本，再点“返回编辑”。此操作应保留草稿且不产生请求用量。

## 排空并备份

1. 用 `sh release.sh status` 记录租约、排队、等待、外部作业和未知写入。执行 `sh release.sh drain`。确认 `accepting=false` 且 `leases=0`。超时后保持关闭，检查旧执行池和在途任务，不能强制清队。
2. 排空期间保留 API、调度及原兼容池。新试跑和追加目标应返回 409。同键重放、用户回复、核实、取消和回调仍可用。准备冷备时暂停外部流量和其他写入者，安排回调方在恢复后重试。
3. 执行 `sh backup.sh save /secure/pair-before-90`，再执行 `sh backup.sh check /secure/pair-before-90`。冷备期间服务停止。保存好配对目录，其中含密钥。只有清单及数据库和 RustFS 的恢复比对都通过后才切换生产。

## 盘点并安装模式

加载同架构候选镜像，在安装目录的 `.env` 中选用候选 `AET_VERSION`。保留原公共配置、卷、密钥和池编号。运行下列命令。新镜像通过 `init` 服务挂载的密钥连接 PostgreSQL。

```sh
umask 077
dc() { docker compose -f compose.yaml "$@"; }
upgrade() { dc run --rm --no-deps -T --pull never init python -m ops.migrations "$@"; }
dc up -d --pull never --wait postgres rustfs
upgrade inventory > before.json
dc run --rm --no-deps -T --pull never init
upgrade inventory > installed.json
```

`inventory` 只读。查看 `schema`、`missing`、`workspaces` 和 `defaults`。旧库没有的表列入 `missing`。0089 升到 0090 时，只增加空间升级记录表。对比两个文件中 `tables` 的每项行数与摘要，确认等待数 `waiting` 和待核实数 `unresolved` 相同。摘要包含公开事件序号、前驱、历史版本、用量和最终请求引用。旧压缩事件允许保留没有请求号的历史记录。迁移器在 0025 回填期间锁表，在同一事务内恢复 0013 的检查约束。

## 分批切换默认主管

1. 维持外部流量隔离。运行 `dc up -d --wait --pull never`。原来启用双池的部署在 `up` 前加 `--profile secondary`。再次执行 `sh release.sh drain`。有旧等待的空间须保留相同池编号、隔离方式、协议 v1 且能运行智能体的执行端。出现 `compatible_worker_required` 时先恢复兼容池，再重试。
2. 用已发布的空间主管 42 第 3 版绑定空间 7。命令返回主管和模型的固定版本。模型来自该主管的不可变发布。个人、预置和其他空间的版本不能作为空间默认主管。不会改写草稿、历史实例和旧任务。
3. 空间 8、9 沿用各自默认值。原来没有默认主管的空间保留空值。每个空间单独提交。中断后原样重跑，已提交项返回 `unchanged` 和原变更号。只有一个空间时才能指定具体版本。

```sh
upgrade apply --workspace 7 --supervisor 42 --version 3
upgrade apply --workspace 8 --workspace 9
upgrade inventory > upgraded.json
sh release.sh status
```

核对 `applied`、`defaults` 和各表摘要。已受理任务可能在开池后继续写入，按任务、回执、公开事件和对端操作号解释增量。未知写入按原号核实，不能重新发送。检查就绪探针和旧请求重放，确认原等待可恢复、试跑用量已分账。执行 `sh release.sh resume` 后恢复外部流量。

## 回退

- 只需撤回默认绑定时，执行 `sh release.sh drain`，再运行 `upgrade rollback --workspace 9 --workspace 8 --workspace 7`。该操作保留 0090、执行进度和审计记录。重复回退返回 `unchanged`。若出现 `default_changed`，由空间管理员核对后来修改的版本，工具会拒绝覆盖。原版本停用时也会拒绝恢复。核对 `upgrade inventory` 后再开放准入。
- 要恢复整套旧版时，先隔离新服务。若备份后有新回执、外部写入或用户回复，先保存现状并逐项对账。直接切回旧快照会丢失这些新增记录。选用新的空目录和新的 Compose 项目名，加载原镜像，运行 `sh /原安装目录/backup.sh restore /secure/pair-before-90`。脚本核对镜像、数据库全表、对象和引用，只启动存储。比对通过后用旧版启动兼容池和服务，核对未决义务后再恢复流量。保持另一套服务隔离，避免重复执行。

[复测方法和证据](../../tests/P6-03/README.md)
