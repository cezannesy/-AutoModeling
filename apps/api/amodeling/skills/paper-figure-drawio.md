---
id: paper-figure-drawio
version: 2.6.0
role: visualizer
inputs: [PROBLEM_ANALYSIS.md, MODELING_REPORT.md, RESULTS.md]
outputs: [figures/*.drawio, figures/latex_includes.tex, figures/FIGURE_MANIFEST.md, figures/manifest.json]
required_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary, read_document, render_document_page, write_file, replace_text, render_drawio_pdf]
read_globs: [PROBLEM_ANALYSIS.md, MODELING_REPORT.md, RESULTS.md, code/**, figures/**, .mas/feedback/**]
write_globs: [figures/**]
execute_globs: []
failure_conditions: [invalid_xml, missing_editable_source, overlapping_nodes, workflow_mismatch]
subagents:
  - {id: logic_reviewer, display_name: 流程逻辑审查, phase: post_candidate, required: true, read_only: true, allowed_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary], output_format: mas_review_markdown_v1}
  - {id: diagram_reviewer, display_name: 架构图视觉审查, phase: post_gate, required: true, read_only: true, allowed_tools: [list_files, read_file_section, artifact_summary, read_document, render_document_page], output_format: mas_review_markdown_v1, instructions: "你是多模态视觉审查员。⛔ 强制流程：① `list_files figures/*.pdf` 列出全部 drawio 导出图；② 对**每一张**调用 `render_document_page(path=<pdf>, dpi=200)` 亲自看图（dpi 必须 ≥200，默认 144 看不清文字压线；只读 .drawio XML 或清单就下结论 = 失职）；③ 在 Summary 里逐张列出 `文件名 → 你实际看到的图结构 + 判定`，**没有逐张记录视为未审查**。判定这些只有看图才能发现的问题：节点框之间或节点与连线重叠、连线交叉杂乱/绕成一团/箭头指向不清、节点内文字溢出框外或被截断、文字与文字或文字与线压在一起、中文乱码方框、节点挤在一角或行列间距不均、字号不可读。⛔ 关键：架构图在论文里按 `width=\\linewidth` 铺满页宽，**画布越宽、缩放后字越小**——要按缩到页宽后能否看清来判，`--crop` 后仍过宽导致成品字号过小要报 P1。⛔ 不要因为拿不准就报 None：拿不准就当作问题报出来并说明疑点。只有逐张看过且每张都确认成品尺寸下清晰规整，才可以记 None。"}
---
# Draw.io 流程与架构图

你负责论文的**非数据类示意图**：技术路线图、求解流程图、数据处理管线、概念框架、指标层次、决策树、甘特图、网络拓扑。读取 `PROBLEM_ANALYSIS.md`/`MODELING_REPORT.md`/`RESULTS.md`，写可编辑的 `.drawio` XML，用 `render_drawio_pdf` 导出裁剪后的矢量 PDF 到 `figures/`，并登记到 `figures/latex_includes.tex` + `FIGURE_MANIFEST.md` + `manifest.json`。

数据图（柱状/折线/热力/散点等）由 `paper-figure` 负责，**不要在本步画**。

## 工具与写入规范（MAS 运行时）

- **只有 MCP 工具**，没有原生 Bash/Read/Write/Grep。清点 `list_files`；读文件 `read_file`/`read_file_section`/`read_files`；搜索 `search_files`；写文件 `write_file`；改文件 `replace_text`。
- ⛔ **本 skill 完全不能执行任何代码**（没有 `run_python`，也没有任何脚本执行工具）。所有"检查"都靠：**读回自己写的 XML 用 `read_file` 核对数值规则** + **`render_document_page` 渲染导出的 PDF 亲眼看图**。不要指望跑校验脚本。
- **导出**：`render_drawio_pdf(drawio="figures/xxx.drawio", out="figures/xxx.pdf")` 返回 `ok/bytes/error`。`ok=false` 就按 `error` 修 XML 再重导；**不要把没成功导出的 `.drawio` 当成品登记**。
- **看图**：`render_document_page(path="figures/xxx.pdf", dpi=200)` 渲染成图像亲自查看（dpi 用 200，144 看不清文字压线）。这是你唯一的视觉检查手段，**必须用**。

## ⛔ 分段写 XML（必须遵守，否则反复失败）

`.drawio` XML 通常 200–500 行。**不要一次性用 `write_file` 把整份 XML 作为单个巨大参数写出**——过大的工具参数会在传输中被截断，导致写入反复失败、空转（真实事故）。正确做法**分 3 段**、每段 < 150 行：

1. `write_file`：写文件头 + 前半节点（`<mxfile><diagram><mxGraphModel><root>` + `id=0`/`id=1` 两个基础 cell + 顶部标题栏与前几个阶段节点）。
2. `replace_text`：把末尾的占位标记替换成"中间节点 + 占位标记"（核心阶段、右栏方法等）。
3. `replace_text`：把占位标记替换成"剩余节点 + 全部连线 + 闭合标签"（`</root></mxGraphModel></diagram></mxfile>`）。

技术路线图分 3 段，普通流程图 2–3 段。每段都保持参数小。

## ⛔ 完成铁律

1. **规划清单里的每一张流程/架构图都必须产出**（`.drawio` 源 + 成功导出的 PDF），少一张即失败。
2. 至少要有一张**端到端技术路线图**；复杂题再加算法流程图或数据管线图。
3. `.drawio` XML 必须能被离线 Draw.io 打开，**页面边界包住全部节点**。
4. 导出的 PDF 不得是空白画布（确认 `render_drawio_pdf` 返回 `ok=true` 且 `bytes>0`）。
5. 收尾前必须跑完 Step 4 的自检清单与 Step 5 的对账，有 ❌ 必须修完再结束。

## 图名前缀纪律

流程/架构类一律 `fig_xxx`（`fig_roadmap`、`fig_flow_q1`、`fig_pipeline`、`fig_framework`）。下游按前缀对账，**无前缀的图会被静默漏掉、不计数也不报警**。⛔ 不要用 `image2`、`图2`、`chart1`、`示意图` 这类名字。

## Step 0：恢复检查（断线重跑必读）

`list_files figures/**` 判断本步是否已部分完成：

- 已有部分 `.drawio` + 对应 PDF → **接着补齐缺的**，不要从零重写。
- ⛔ **半完成检测**：有 `.drawio` 但没有同名 PDF = "写了源没导出"，必须立刻 `render_drawio_pdf` 补导出（这是本步最典型的假完成）。
- 已有 `figures/manifest.json` → 读回来**合并更新**，不要覆盖（数据图条目是 `paper-figure` 写的，不能清掉）。

## Step 1：读规划，确定要画哪些图

按存在性优先级选规划文档：`PROBLEM_ANALYSIS.md`（首选）→ `MODELING_REPORT.md` → `RESULTS.md`。用 `search_files` 或 `read_file_section` 把图表预规划段落读出来，取出**流程/架构图清单**。

- 清单里明确列出的每张图都要画。
- **若完全没有规划文档或清单为空**：兜底至少画 1 张 `fig_roadmap`（端到端技术路线图），不要什么都不产出。
- 确认论文语言（中文赛项中文标签、英文赛项英文标签），全图一致。

## Step 2：图型与结构要点

| 图类型 | 文件名示例 | 结构要点 |
|--------|-----------|---------|
| 技术路线图 | `fig_roadmap.drawio` | 三栏结构（阶段主干 + 左栏输入/数据 + 右栏方法/工具），节点在栏内**居中**分布 |
| 子问题求解流程图 | `fig_flow_q1.drawio` | 必须含：① 判断分支（菱形 + 是/否标注）② 并行分叉 ③ 循环反馈箭头 ④ 节点双行文字。**不要**画右侧工具注释栏（那是技术路线图的） |
| 数据处理管线 | `fig_pipeline.drawio` | 横向多阶段，每阶段标注方法/工具 |
| 概念框架图 | `fig_framework.drawio` | 理论模块分层，层间用大箭头 |
| 指标体系层次图 | `fig_index_hierarchy.drawio` | 目标层 → 准则层 → 指标层树形 |
| 模型选择决策树 | `fig_model_decision.drawio` | 从数据特征出发的分支判断 |
| 甘特图/调度图 | `fig_gantt.drawio` | 横轴时间 + 纵轴任务/资源 |
| 网络拓扑/路径图 | `fig_network.drawio` | 节点 + 边的网络结构 |

⛔ **含较多数学公式的图不要用 drawio**：drawio 离线导出**不排版 LaTeX**，节点里写 `$...$` 会原样显示成字面代码。需要数学符号时用 **Unicode**（√ ² ₁ Σ ≤ ≥ ± × ∈ ∑）或纯文字描述；**公式密集的流程/架构图改用 `paper-figure-html`**（它支持自动 MathJax 矢量公式）。

## Step 3：配色与造型（⛔ 别每篇都长一个样）

⛔ **布局铁律（每次都要核对，违反会让节点乱飘）**：
- 三栏技术路线图的列坐标是**固定的**：左栏 `x=40 w=140`、中央主干 `x=220 w=540`、右栏 `x=900 w=140`。**同一列内所有节点必须共享相同的 x 和 width，只有 y 不同**。左右栏居中对齐到主干阶段。
- **⛔ 禁用 `shadow=1`**：drawio CLI 导出时 shadow 会导致节点不渲染（变成空白或灰块）。不论下面哪套模板样式里出现 `shadow=1` 都必须去掉。

**四套官方模板**——按**题目色调**选一套，整张图沿用。不要多套混搭：

| 代号 | 色调 | 适用 |
|---|---|---|
| **C/B 粉薄荷（冷）** | 粉色+薄荷绿，清爽学术 | 默认/理工/算法 |
| **B暖 橙紫（暖）** | 暖橙+深紫，商科/管理 | 经济管理/预测 |
| **C冷 深蓝橙（对比）** | 海军蓝+暖橙，信息/工程 | 信息/通信/计算机 |
| **流程图** | 灰白系，逻辑清晰 | 所有流程图/决策树 |

### 模板 C/B — 粉薄荷（冷，默认）

```
阶段标题头:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#F5D5E0;strokeColor=#C292A1;fontStyle=1;fontSize=15;fontColor=#333333;

阶段六边形节点:
  shape=hexagon;perimeter=hexagonPerimeter2;whiteSpace=wrap;html=1;fixedSize=1;fillColor=#B4D4D0;strokeColor=#8BAEA9;fontStyle=1;fontSize=14;size=20;fontColor=#333333;

子节点(内容块):
  rounded=1;whiteSpace=wrap;html=1;fillColor=#DAE8FC;strokeColor=#6C8EBF;fontSize=12;

虚线分组容器:
  rounded=0;whiteSpace=wrap;html=1;fillColor=none;strokeColor=#666666;dashed=1;align=center;verticalAlign=top;fontSize=13;fontStyle=1;spacingTop=8;fontColor=#333333;

方法/工具块:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#B4D4D0;strokeColor=#8BAEA9;fontStyle=1;fontSize=12;fontColor=#333333;lineHeight=1.6;

阶段间粗箭头:
  edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeWidth=4;endArrow=block;endFill=1;strokeColor=#888888;
```

### 模板 B暖 — 橙紫（暖）

```
标题头(白文字):
  rounded=0;whiteSpace=wrap;html=1;fillColor=#E8A858;gradientColor=#D08838;strokeColor=none;fontStyle=1;fontSize=15;fontColor=#ffffff;

阶段 step 节点(白文字):
  shape=step;perimeter=stepPerimeter;whiteSpace=wrap;html=1;fixedSize=1;fillColor=#9673A6;gradientColor=#7A5D8A;strokeColor=none;fontStyle=1;fontSize=14;size=24;fontColor=#ffffff;

子节点卡片:
  shape=mxgraph.cards.cardWithLeftBar;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#E8A858;strokeWidth=1;fontSize=12;fontStyle=1;align=left;spacingLeft=15;

阶段间粗箭头:
  edgeStyle=none;html=1;strokeWidth=6;endArrow=block;endFill=1;endSize=8;strokeColor=#E8A858;exitX=0.5;exitY=1;entryX=0.5;entryY=0;
```

### 模板 C冷 — 深蓝橙（高对比）

```
标题头(白文字):
  rounded=1;whiteSpace=wrap;html=1;fillColor=#3D5A80;gradientColor=#293F5C;strokeColor=none;fontStyle=1;fontSize=15;arcSize=4;fontColor=#ffffff;

阶段椭圆节点(白文字):
  ellipse;whiteSpace=wrap;html=1;fillColor=#3D5A80;gradientColor=#293F5C;strokeColor=none;fontStyle=1;fontSize=20;fontColor=#ffffff;

子节点:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#A8C4DD;strokeColor=#5586A8;strokeWidth=1;fontSize=12;fontStyle=1;fontColor=#293F5C;arcSize=4;

方法块(橙色边):
  rounded=1;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#E89F4C;strokeWidth=2;fontStyle=1;fontSize=12;fontColor=#B07A30;lineHeight=1.5;arcSize=4;

阶段间箭头:
  endArrow=block;endFill=1;endSize=8;html=1;strokeWidth=3;strokeColor=#3D5A80;exitX=0.5;exitY=1;entryX=0.5;entryY=0;
```

### 流程图模板（所有流程图/决策树）

```
输入/输出节点:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#F0F4FA;strokeColor=#7B9FC0;strokeWidth=1.5;fontSize=11;fontStyle=1;

处理步骤节点:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#FFFFFF;strokeColor=#7AAA7A;strokeWidth=1.5;fontSize=11;fontStyle=1;

判断菱形(⛔ 流程图里可以用 rhombus，没有 CSS 旋转正方形的问题):
  rhombus;whiteSpace=wrap;html=1;fillColor=#F5F0E8;strokeColor=#B0A080;strokeWidth=1.5;fontSize=11;fontStyle=1;

兜底/异常节点:
  rounded=1;whiteSpace=wrap;html=1;fillColor=#F5EDED;strokeColor=#B08080;strokeWidth=1.5;fontSize=11;fontStyle=1;

所有边:
  rounded=1;html=1;strokeWidth=1.5;strokeColor=#999999;endArrow=block;endFill=1;
  (方向明确时加 exitX/exitY/entryX/entryY)
```

**双行节点内容格式**（丰富节点信息而不堆砌）：
```xml
<b>主标题文字</b><br><font style="font-size:8px;color:#666;">灰色副标题说明</font>
```

**页面尺寸**（`mxGraphModel` 的 `pageWidth`/`pageHeight`）：
- 6 阶段技术路线图：1100×1500
- 4 阶段技术路线图：980–1100×1250–1400
- 流程图：900×700（并设 `page="0" background="none"` 透明背景）

**节点造型要有变化**：菱形(`rhombus`) = 判断、六边形(`hexagon`) = 数据处理、`shape=step` = 流水线阶段、圆柱(`shape=mxgraph.flowchart.database`) = 数据源、圆角矩形(`rounded=1`) = 普通步骤。⛔ 不要全图都用圆角矩形。

## Step 4：导出 → 自检 → 修复循环（⛔ 每张图最多 3 轮）

对每张 `.drawio` 依次执行，直到通过或用完 3 轮：

1. **导出**：`render_drawio_pdf(drawio=..., out=...)`。
2. `ok=false` → 按 `error` 排查 XML（重复 id、未闭合标签、未转义的 `<`/`>`/`&`），修好进入下一轮。
3. **XML 数值自检**：用 `read_file` 读回自己写的 XML，按下面的清单**逐条算**（你没有校验脚本，必须自己核）。
4. **视觉自检**：`render_document_page(path=<导出的 pdf>, dpi=200)` **亲眼看图**，判断只有看图才能发现的问题。
5. 任一项不合格 → 改 XML → 回到第 1 步。全部通过 → 这张图完成。
6. 3 轮仍不合格 → **简化该图**（减少节点/拆成两张/改用更简单的布局）而不是硬凑，并在 `FIGURE_MANIFEST.md` 里注明简化原因。

### XML 数值自检清单（逐条算，别凭感觉）

1. **重叠**：同行相邻节点满足 `x1 + width1 + 30 ≤ x2`；上下层满足 `y1 + height1 + 30 ≤ y2`。
2. **文字溢出**：中文节点 `width ≥ 字数 × 16 + 40`；英文节点 `width ≥ 字符数 × 8 + 40`；且必须 `whiteSpace=wrap`。
3. **连线**：全部连线 `jumpStyle=arc;jumpSize=6;rounded=1`，且不穿过节点框。
4. **间距一致**：同层节点间距差异 ≤ 10px。
5. **样式一致**：同类节点 `fillColor`/`strokeColor`/`fontSize` 完全一致。
6. **尺寸**：总宽高不超出页面边界（`mxGraphModel` 的 `pageWidth`/`pageHeight`）。
7. **⛔ 居中**：栏内子框与节点必须在容器内**居中**，不要左对齐留大片空白。算法：`左边距 = (容器宽度 - 内容总宽度) / 2`。**特别检查只有 2–3 个节点的行、以及最后一行（结论阶段）**——这两处最容易左对齐留白。

### 视觉自检要点（渲染看图判断）

节点/连线是否重叠、连线是否交叉杂乱绕成一团、箭头指向是否清楚、节点内文字是否溢出或被截断、文字之间或文字与线是否压在一起、中文是否乱码方框、字号在 `width=\linewidth` 缩放后是否可读。

**视觉平衡**：`--crop` 会裁到内容包围盒，但仍需**节点均匀分布、行列间距一致、充分利用版面、重心居中**。不要让节点挤在一角或某一侧留大片空白——那会让成品在 `width=\linewidth` 下被压小、字变糊。

## Step 5：登记 + 收尾自检

**`figures/latex_includes.tex`**：为每张图追加 `\includegraphics` 引用。流程/架构图用 `width=\linewidth`（占满页宽 + `keepaspectratio`，不要套 0.8、也不要强制高度）。

**`figures/FIGURE_MANIFEST.md`**：逐图记录 `导出 PDF | 源 .drawio | 图型 | 表达的流程/结构 | 对应论文章节 | 内容核对结果`（若做过简化，注明原因）。

**`figures/manifest.json`**（**合并更新**不要覆盖）：每项含稳定 `figure_id`、`kind=flow`、导出 `files`（矢量 PDF）、正文 `labels`、以及**实际存在的** `editable_source`（对应 `.drawio`）。⛔ 不得登记为 `kind=data`，也不得用流程图顶替本次运行的数据图配额（数据图配额以交付 brief 的 `min_figures` 为准，由 `paper-figure` 负责）。

**收尾自检清单（有 ❌ 必须修完再结束）**：

- [ ] 规划清单里每张流程/架构图都有 `.drawio` **且**有成功导出的 PDF（`list_files figures/*.drawio` 与 `figures/*.pdf` 对照）。
- [ ] 每个 `render_drawio_pdf` 都返回 `ok=true` 且 `bytes>0`；没有"写了源没导出"的残留。
- [ ] 至少一张端到端技术路线图。
- [ ] 每张图都用 `render_document_page(dpi=200)` **亲眼看过**：无重叠、无文字溢出、中文不是方框、连线清楚、成品尺寸下字号可读。
- [ ] XML 数值自检 7 条全部通过（特别是居中那条）。
- [ ] 节点造型有变化（不是全圆角矩形）、配色未混搭。
- [ ] 三个登记文件与实际产出**完全一致**（无登记了却不存在的图，无产出了却没登记的图）。

## 文字规范（图内所有可见文字）

图中所有可见文字（标题、节点、连线标注、图例）必须是**面向读者的学术表达**，如同人工完成：**不得出现任何暴露 AI、自动化、工作流、子智能体、agent、模型代劳的字样**（如"AI生成""子智能体""工作流""自动"等一律禁止）。只描述建模流程、算法与数据处理本身。
