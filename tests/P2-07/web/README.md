# X20-01 文件冲突、历史与预览

从正式 Chromium 页面以普通用户身份发起一个任务并取消排队。两页同时以第 1 版为基础编辑月报。实际 API、PostgreSQL 和 RustFS 共同保存版本，没有发送推理请求。

- 一页发布正文成为第 2 版，另一页提交附表得到 409。服务保留第 3 版供比较。重新打开[合并编辑器](merge.png)时左栏是待补的附表，右栏是最新正文。合并后下载第 4 版，与预期正文、附表逐字一致。回看第 3 版仍是原附表，并指明已合入第 4 版。
- [单独删除后](history.png)，第 4 版仍可按历史授权下载。390 像素窗口没有横向溢出，搜索框和文件列表不重叠。
- [百万字符预览](preview.png)返回 65,535 字节，最后一个 UTF-8 字符完整，下载校验全部一百万字符。预览服务端耗时 686 毫秒，从输入全文并新建文件到显示首屏共 3.55 秒，包含浏览器输入与上传时间。

[接口与操作记录](verified.jsonl)保留请求号、响应状态和耗时。复跑前离线构建 Web 并在项目根目录执行以下命令。

```powershell
$env:PYTHONPATH=$PWD.Path
$env:AET_WEB_DIST=Join-Path $PWD web/dist
uv run --offline --frozen python tests/P2-07/web/managed.py ([guid]::NewGuid().ToString("N"))
```
