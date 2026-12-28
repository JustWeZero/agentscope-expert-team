# 公共空间工具映射与撤权

在 `30aa41a` 的生产构建中，[选择共享包](repro-before.png)后[映射结果](repro-after.png)丢失了“空间共享”和包编号。用例提交为 `6305ef6`。

在 `c4ea992` 的临时库上运行[场景 F](../shared_package.py)。三个账号发布同名包，两个共享包的编号分别为 2 和 4。成员在 Chromium 中[选择 2 号包](before.png)，[映射](after.png)、保存、[刷新重开](reopened.png)、发布、[试跑预览](trial.png)和[直接点名确认](direct.png)均保留包编号与版本。

[独立服务与页面记录](run.jsonl)显示，检测只执行初始化与枚举。点名产生一次查询，返回 12 和 `stock-B-2026-12-01`。停用及发布第二版后，第一版的映射与预览均返回 409。移除成员后，第二版旧预览提交返回 409，旧试跑计划返回 404，未新增业务调用。映射耗时为一次点击至选项显示的观测，包含浏览器与本机网络时间，未对比性能差异。

首次独立运行基于 0082，使用当时的 `personal.install_package` 准备已安装的鉴权包。[合并后复跑](integrated.jsonl)使用 `83e85d1` 的全新 0083 库，三个账号均通过正式 API 预览、安装、发布，使用各自的已授权变量。映射、点名及撤权结果一致。场景 F 的浏览器操作从选择工具开始，不作为页面首次安装验收。测试只使用临时账号和合成库存。

在工程根目录执行以下命令，截图写入 `.runtime/shared-package`。

```powershell
$env:PYTHONPATH = $PWD.Path
$env:PYTHONUTF8 = '1'
$env:OPENBLAS_NUM_THREADS = '1'
npm.cmd run build --prefix web
.venv/Scripts/python.exe tests/P4-07/shared_package.py
```

同一修复的回归命令如下。pytest 通过 59 项，其余脚本均退出 0。浏览器脚本使用未占用的运行名。

```powershell
.venv/Scripts/python.exe -m pytest -q tests/P1-22 tests/P2-01 tests/P2-02 tests/P2-04 tests/P2-05 tests/P4-03 tests/P4-07
.venv/Scripts/python.exe tests/P1-22/integration.py
.venv/Scripts/python.exe tests/P2-01/options.py
.venv/Scripts/python.exe tests/P2-01/web/verify.py shared_package1
.venv/Scripts/python.exe tests/P2-02/web/versions.py shared_package1
.venv/Scripts/python.exe tests/P4-07/check.py
```
