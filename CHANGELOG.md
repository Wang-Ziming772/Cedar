# Cedar 版本记录

## [2.0.0rc2]

公开源码版保留研究问答、论文实验对比、技术文档双版本核验，以及证据定位与离线评测报告。SQLite 中的 `background_jobs` 保存后台任务状态。

- Windows 统一使用 React 与 WebView2。`install-windows-launcher.ps1` 将 `Cedar.lnk` 指向 `dist\windows\desktop\Cedar.exe`。
- Embedding 与 Reranker 通过可选 HTTP 接口提供。默认使用 SQLite FTS5，启动时不下载模型或请求推理服务。
- 只分发空白凭据模板、代码、固定评测数据与公开示例。原始评测结果保留独立的文件校验清单。
