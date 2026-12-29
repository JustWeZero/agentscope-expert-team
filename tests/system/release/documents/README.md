# 文档修订版对齐回归（X27-01）

在项目根目录运行，使用项目测试依赖、Docker 和 P2-14 夹具所需的本机镜像。不要加 Python 的 `-O`，测试使用断言。可在脚本名后按空格追加下表的场景名，默认跑全部四项。

```powershell
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force .runtime/p6/documents | Out-Null
python tests/system/release/documents/run.py *> .runtime/p6/documents/final.log
if ($LASTEXITCODE -ne 0) { throw '文档分析回归失败，检查 final.log' }
Select-String -Path .runtime/p6/documents/final.log -Pattern '^\{"event":' |
    ForEach-Object Line | Set-Content -Encoding utf8 .runtime/p6/documents/final.jsonl
```

空间所有者发布两名编辑与一名主管。普通成员从自己的目录发起《审校规则》审查。投稿编辑提问，复核编辑先完成文件 v1 的分析。成员补充依据后，只有投稿编辑恢复。两个步骤均要求提交时限、标注修订版并引用包含“审校规则”的文件。相同回复重放返回原回执，换请求键重交被拒绝。

| 场景 | 投稿和复核最终引用的文件版本 | 应出现的交付 | 模型生成请求 |
|---|---|---|---:|
| same | v1、v1 | R1 投稿三天、复核五天 | 8 |
| changed | v2、v2 | 仅重算复核，R2 投稿四天、复核七天 | 11 |
| unknown | v2、v1 | 投稿文件无修订标识，澄清后仍未知，保留分项和缺口 | 9 |
| conflict | v2、v1 | R2 复核条款缺页，保留 R2 投稿和 R1 复核的差异 | 9 |

检查每个场景的 `impact`、`delivery`、`verified` 行。文件 v2 指同一文件的第二次保存，是否有 R2 修订标识须另查正文。交付的每个 `ref` 和成果版本要能回查到对应编辑、原文和同一文件版本。完整答复核对两项时限。部分交付没有综合答复，即使有可打开的分项引用，也不能输出同版结论。成员不能读取草稿，发布人不能读写其他成员的任务文件或查看其成果。

每个场景对照受控对端的生成请求与数据库 `model_call`，不计分词请求。投稿共三次，含一次提问、一次文件读取和一次作答。复核每个执行分支两次，改版额外新增一个只读分支。主管同版三次，其他场景四次。生成次数与执行分支数分开核对。

这是本机候选回归。临时 PostgreSQL、RustFS、成员会话、HTTP API、调度租约、工具读文件及交付检查走实际实现。模型只使用回环受控对端，工具请求与回答由测试指定。和 P3-10 相同，进程内执行器补充文件工具所需的分配句柄。此项不验证模型自主判断、独立沙箱进程或麒麟现场部署。
