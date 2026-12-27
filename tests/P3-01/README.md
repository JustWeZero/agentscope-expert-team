# G01 主管发布与交付条件

[浏览器联验](onsite.py)在独立 PostgreSQL、RustFS 和 Chromium 运行。管理员发布[团队约束](policy.png)，限制首项只能使用 calculate，再让[复核步骤](step.png)等待登记成果，要求结论文件包含两项指定内容。测试经 API 读取发布快照，逐次使用普通成员的最新候选权限。

- 完整的固定成果通过。批号不匹配或日期缺失、文件缺少依据时均未通过。数量 0 和有差异 false 都是有效值。
- 改用另一个版本、越过前置、扩大并行预算受到限制。更新草稿并请求未授权工具时发布返回 409，原发布版保持一致。停用清点专家后[版本页列出登记缺口](withdrawn.png)，完整的旧成果也无法再通过。
- [实测](verified.jsonl)交替读取两个发布历史各五次，普通专家中位数 111.95 ms，主管 121.55 ms。未发起模型请求，任务数为零。派工、实际文件取证和最终答复分别由 P3-05 至 P3-10 继续验证。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:AET_WEB_DIST = Join-Path $PWD web/dist
npm.cmd --prefix web --offline run build
.venv/Scripts/python.exe -B -m pytest -q tests/P3-01
.venv/Scripts/python.exe -B tests/P3-01/onsite.py ([guid]::NewGuid().ToString('N'))
```
