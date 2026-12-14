# 论文检索与证据核验评测

从项目根目录执行。冻结版的 [20 份公开结果](results/release.json) 保留原始校验值。使用本目录的 `results/index.html` 可以离线检查逐题排名、证据覆盖与实验表格，浏览器无需连接 Cedar。

```powershell
python -m evals.papers.verify_release
python -m evals.papers.report --check
```

## 数据和口径

- [论文清单](manifest.json)指定论文版本与哈希。[问题集](cases.jsonl)按论文划分开发集和留出集，包含无法从材料回答的负例。[扩展集](extension.json)单独统计。
- 检索实验限定单篇论文。MRR@8 为前八名中首个命中标注证据的倒数排名的平均值，未命中计 0。只在有答案的题目上计算。命中一个片段与覆盖全部必需证据是两项不同的指标。
- [原始排名](results/retrieval.csv)和[改进双栏顺序后的排名](results/layout-retrieval.csv)是两次不同的实验。逐步对照时要固定解析版本、输入文件和候选数。
- [论文表格](results/comparison.json)的精确匹配仅覆盖预先选择的单元格。[端到端结果](results/frozen.json)还涉及生成、引用、缺证与主张核查，不能用检索得分代替。
- 当前公开源码通过 HTTP 接入可选模型。服务权重、量化、分词、数值精度、截断和批处理策略可能影响排名。历史报告中的设备与用时记录来自原评测环境。

## 选做实验

以下命令使用 `uv sync --frozen` 安装的环境。`fetch` 会下载固定版本的公开论文到 `tmp/research-accept/papers/`，请按来源许可使用。`check` 检查本地文件与标注。只查看随附的报告无需下载论文。

```powershell
uv run --frozen python -m evals.guarded fetch -m evals.papers fetch
uv run --frozen python -m evals.guarded check -m evals.papers check
uv run --frozen python -m evals.guarded sparse -m evals.papers sparse --split dev --only monobert-1
```

如需运行完整的混合检索对照，请先按[配置说明](../../CONFIGURATION.md)接入两个模型服务。下面的命令会将论文片段与查询发送给这两个端点，服务可能收费。评测使用独立的 SQLite 和内存 Qdrant，不连接桌面工作区的向量库。

```powershell
uv run --frozen python -m evals.guarded --services hybrid -m evals.papers retrieval --split holdout
```

`evals.guarded` 为每次实验创建独立目录，限制运行时间，默认关闭模型与搜索服务。`--cloud` 允许 DeepSeek 请求，`--web` 仅配合公开检索用例使用。运行目录可能保存原文与服务响应，禁止提交真实实验目录。
