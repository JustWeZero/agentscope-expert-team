# P3-09 未决写入实测

在本地分支 `7f3441b` 用临时 PostgreSQL、独立 HTTP 进程与 SQLite 账本测试。每次 POST 都会入账，对端不去重。用测试控制器签发合成意图和启动第二次尝试，经队列领取真实票据。清理和脱敏后的计数、原始计时样本见 [observations.jsonl](observations.jsonl)。无外网写入或业务凭据。

| 断点 | 原号查询 | 入账 | 第二次尝试 |
|---|---|---:|---|
| 发送标记已提交，进程在发出前终止 | 不支持 | 0 | 保持未知 |
| 入账后断流，进程终止 | 不支持 | 1 | 保持未知 |
| 标记后终止，对端没有记录 | 两次 GET 均为 404 | 0 | 保持未知 |

三例均拒绝再次发送，停止跟踪后仍未知，且不再主动查询。仅有发送标记时没有观测时间。删除竞态中，用户查看时有 1 笔，提交删除时已入账 2 笔。删除保留 11 个核实字段。错误身份和仅受理均不能清除。第一笔按原号 GET 核实，第二笔迟到回执只清除对应记录，未决数依次为 2、1、0。原任务、意图、操作、事件、发件箱和检查点均不存在，无模型请求。另跑 P1-12 共 9 POST、9 GET，各操作最多入账一次。

API 另以发布版验证使用前提示、只读例外、停止跟踪幂等和删除前清单。换用户、错任务和删除后查询均返回 404，试图提交远端状态返回 422。回执由受信适配器提交，核实角色单独授权。本测仅覆盖测试适配器，未接生产服务。

## 原号查询恢复耗时

同一数据库、空账本和第二次尝试票据，交替运行 `c6cb071` 和当前版本的恢复与操作模块。每版预热一次，再各取 5 次。样本第一列从调用 restore 到未知写入阻断，第二列为其中的本机 HTTP 时间，单位毫秒。中位数分别为 45.808、46.006，HTTP 部分为 21.283、20.525。差值 0.198 毫秒落在样本波动内。每次只有一次原号 GET，0 POST、0 检查点对象、0 字节读取。此指标不含进程启动或领取票据，未决时没有后续业务进展。

## 复测

在仓库根目录、已安装项目依赖的 Python 3.12 环境与本机 Docker 上执行。性能对照需保留基线提交。

```powershell
$env:PYTHONPATH=(Get-Location).Path
$env:PYTHONUTF8='1'
python tests/P3-09/operations/api.py
python tests/P3-09/operations/faults.py
python tests/P3-09/operations/performance.py
python tests/P1-12/run.py operations
python -m pytest -q tests/P1-15/c/test_recovery.py::test_unresolved_operation_uses_original_number tests/P1-15/c/test_recovery.py::test_exact_receipt_replay_and_durable_limits
```
