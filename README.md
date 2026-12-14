# Cedar

**面向科研论文与技术文档的证据驱动型研究 Agent**

Evidence-grounded research for academic papers and technical documentation.

给 Cedar 几篇论文，问它「这个数字来自哪一个实验？和另一篇文章的结果能直接比较吗？」它会把结论和 PDF 页码、表格行列、原文片段放在一起。缺少证据的单元格保留为空，数值不一致的来源可以并排复查。

[使用示例](docs/cedar-research-guide.md) · [检索接口配置](CONFIGURATION.md) · [逐题评测数据](evals/papers/results/) · [下载源码 ZIP](https://github.com/Wang-Ziming772/Cedar/releases/tag/v2.0.0-rc.2)

![Cedar 论文实验对比与原文定位](docs/images/cedar-experiment-source.png)

## 从一个真实问题开始

在 [monoBERT 原文表 1](https://arxiv.org/pdf/1901.04085v5#page=3) 中，BERT Large 在 MS MARCO Eval 上的分数为 35.8。[ColBERT 表 1](https://arxiv.org/pdf/2004.12832v2#page=7) 转引的数值为 35.9。两者相差 0.1。要判断原因，还需要核查数据集划分、训练条件和版本。

- **即时查阅**支持限定文件、结合网络补查，或直接在空工作区研究公开资料。回答中的引用可以回到文档页和具体证据。
- **论文实验对比**提取模型、数据集、指标、数值与出处。先判断口径是否一致，再计算差值。复核时可以只重查有争议的条目。
- **双版本核验**对照两版技术文档，定位参数、单位、默认值和适用条件的变化。仓库附带[小型示例文档](tests/fixtures/workbench/)。
- **可追溯的执行过程**记录检索排名、证据筛选、引用与任务检查点。用户可以停止任务、回看报告或根据仍然可用的证据重新回答。

![技术文档双版本核验](docs/images/cedar-version-review.png)

## 评测结果与边界

原始冻结版在 **10 篇公开论文、50 道人工构造的问题**上做了检索评测。按论文划分开发集和留出集。下表只统计留出集的 **24 道有答案问题**，每题指定一篇论文，使用原始查询，不经过 LLM 筛证。首位命中要求排名第一的片段命中标注证据。

| 检索阶段 | 首位命中 | Hit@8 | MRR@8 |
| --- | ---: | ---: | ---: |
| SQLite FTS5 | 8/24 | 17/24 | 0.461 |
| 向量检索 | 9/24 | 19/24 | 0.492 |
| RRF 融合 | 10/24 | 21/24 | 0.573 |
| 融合后重排 | 15/24 | 22/24 | 0.729 |

[原始逐题记录](evals/papers/results/retrieval.csv) · [汇总与参数](evals/papers/results/retrieval.json) · [后续双栏解析对照](evals/papers/results/layout-retrieval.csv)

- **实验表格**的固定样例中，30 个目标数值全部匹配，7 个空值仍为空，保留 2 处待核对分歧。[核验记录](evals/papers/results/comparison.json)
- **端到端回答**仍可能遗漏证据。例如最初 12 题的回答测试中，14 组必需证据里有 12 组被检索到，最终引用覆盖 4 组。[原始回答评测](evals/papers/results/frozen.json)与[独立扩展集](evals/papers/results/extension.json)分开统计。
- 以上是特定样本和配置下的历史结果。原评测使用 Qwen3-Embedding-0.6B 与 Qwen3-Reranker-0.6B。本公开版保留服务接口，默认只用全文检索，不附权重。检索命中率不能直接推导为答案准确率。

下载源码后，直接用浏览器打开 [evals/papers/results/index.html](evals/papers/results/index.html) 查看离线交互报告。用 Python 3.12 在项目根目录运行以下命令可校验评测文件与报告，不需要密钥和模型。

```powershell
python -m evals.papers.verify_release
python -m evals.papers.report --check
```

## 在 Windows 本机运行

面向 Windows 10/11 x64，准备 Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js 22 LTS（含 npm）、.NET Framework 4.8 和 [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)。在解压目录或克隆后的项目根目录执行以下命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap.ps1
```

脚本从锁文件安装依赖，获取本机 Qdrant 和 WebView2 SDK，构建唯一的 React 界面，并通过 `install-windows-launcher.ps1` 创建桌面快捷方式 `Cedar.lnk`。无需 Docker。已有同名快捷方式时可追加 `-SkipShortcut`，然后直接打开 `dist\windows\desktop\Cedar.exe`。

首次打开时创建管理员并填写自己的 DeepSeek API Key。默认请求模型为 `deepseek-flash`。本机配置保存在 `.env`，数据保存在 `data/`。请使用干净的工作目录。公开包没有预置账号、数据库、模型文件或可用的 API Key。

**数据边界**　回答与模型核查会将问题和选中的证据发给 DeepSeek。可选网页检索需要自行配置 Tavily。向量化与重排默认关闭，启用后会向所配置的服务发送文本。涉及未公开研究资料时，请先确认允许的数据范围。详见[配置说明](CONFIGURATION.md)。

## 实现与代码导航

| 模块 | 关键实现 |
| --- | --- |
| [Agent](app/agent/) | LangGraph 编排、研究模式下的 ReAct 工具调用、证据筛选与引用核查 |
| [解析与索引](app/ingestion/) | PDF 文本、章节与表格定位，切块、内容哈希及增量索引 |
| [检索](app/retrieval/) | SQLite FTS5、可选 Qdrant 向量召回、RRF、候选去重和可选重排 |
| [核验](app/verification/) | 版本快照、实验条件、数值证据、任务恢复与报告 |
| [服务](app/api/) | FastAPI、SSE、工作区权限、SQLite 和 Alembic |
| [桌面端](desktop/src/) | React、TypeScript、流式 Markdown 与 KaTeX，使用 [WebView2](launcher/Cedar.Desktop/) 承载 |
| [评测](evals/papers/) | 公开论文清单、逐题证据标注、召回与重排对照、离线报告 |

## 开发验证

```powershell
uv sync --frozen
npm.cmd --prefix desktop ci
npm.cmd --prefix desktop run build
uv run --frozen python -m pytest tests/unit -q
uv run --frozen python -m pytest tests/e2e -q
```

浏览器测试使用 Playwright Chromium 或本机 Edge。单测与桌面交互测试使用模拟服务。另有可选的[论文评测流程](evals/papers/README.md)。扫描 PDF、复杂跨页表格、图中数字和不规则分栏需要人工复核。第三方示例文档的来源与许可见 [NOTICE](evals/fixtures/workbench/NOTICE.md)。
