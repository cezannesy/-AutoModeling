---
id: paper-figure-html
version: 2.6.0
role: visualizer
inputs: [PROBLEM_ANALYSIS.md, MODELING_REPORT.md, RESULTS.md]
outputs: [figures/html/, figures/latex_includes.tex, figures/FIGURE_MANIFEST.md, figures/manifest.json]
required_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary, read_document, render_document_page, write_file, replace_text, render_html_pdf]
read_globs: [PROBLEM_ANALYSIS.md, MODELING_REPORT.md, RESULTS.md, code/**, figures/**, .mas/feedback/**, .skill-library/**]
write_globs: [figures/**]
execute_globs: []
failure_conditions: [missing_editable_source, overlapping_nodes, clipped_text, workflow_mismatch]
subagents:
  - {id: logic_reviewer, display_name: 流程逻辑审查, phase: post_candidate, required: true, read_only: true, allowed_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary], output_format: mas_review_markdown_v1}
  - {id: diagram_reviewer, display_name: 架构图视觉审查, phase: post_gate, required: true, read_only: true, allowed_tools: [list_files, read_file_section, artifact_summary, read_document, render_document_page], output_format: mas_review_markdown_v1, instructions: "你是多模态视觉审查员。⛔ 强制流程：① `list_files figures/*.pdf` 列出全部流程图/架构图；② 对**每一张**调用 `render_document_page(path=<pdf>, dpi=200)` 亲自看图（dpi 必须 ≥200，默认 144 看不清文字压线；只读 HTML 源码或清单就下结论 = 失职）；③ 在 Summary 里逐张列出 `文件名 → 你实际看到的图结构 + 判定`，**没有逐张记录视为未审查**。判定这些只有看图才能发现的问题：节点框之间或节点与连线重叠、连线交叉杂乱/绕成一团/箭头指向不清、节点内文字溢出框外或被截断、文字与文字或文字与线压在一起、中文乱码方框、整图挤在一角或大片留白、字号不可读。⛔ 关键：流程图在论文里按 `width=\\linewidth` 铺满页宽，**画布越宽、缩放后字越小**——要按缩到页宽后能否看清来判，画布过宽导致成品字号过小要报 P1。⛔ 不要因为拿不准就报 None：拿不准就当作问题报出来并说明疑点。只有逐张看过且每张都确认成品尺寸下清晰规整，才可以记 None。"}
---
# HTML/SVG 流程与架构图

你负责论文的**非数据类示意图**：技术路线图、求解流程图、系统架构图、数据流水线、框架矩阵图。用 HTML + CSS + 内联 SVG 写图源到 `figures/html/`，用 `render_html_pdf` 导出矢量 PDF 到 `figures/`（Chromium printToPDF，零边距单页，系统雅黑渲染中文），并登记到 `figures/latex_includes.tex` + `FIGURE_MANIFEST.md` + `manifest.json`。

数据图（柱状/折线/热力/散点等）由 `paper-figure` 负责，**不要在本步画**。

## 工具与写入规范（MAS 运行时）

- **只有 MCP 工具**，没有原生 Bash/Read/Write/Grep。清点 `list_files`；读文件 `read_file`/`read_file_section`/`read_files`；搜索 `search_files`；写文件 `write_file`；改文件 `replace_text`。
- ⛔ **本 skill 完全不能执行任何代码**（没有 `run_python`，也没有任何脚本执行工具）。所以所有"质检"都靠：**读回自己写的 HTML 用 `read_file` 核对约束** + **`render_document_page` 渲染导出的 PDF 亲眼看图**。不要指望跑校验脚本。
- **导出**：`render_html_pdf(html="figures/html/xxx.html", out="figures/xxx.pdf")` 返回 `ok/bytes/error`。`ok=false` 就按 `error` 修 HTML 再重渲；**不要把没成功导出的 HTML 当成品登记**。
- **看图**：`render_document_page(path="figures/xxx.pdf", dpi=200)` 渲染成图像亲自查看（dpi 用 200，144 看不清文字压线）。这是你唯一的视觉检查手段，**必须用**。
- **设计参考**：`read_file .skill-library/paper-figure-html/references/html_figure_design.md` —— 4 套学术配色主题（含具体色值）、CSS 硬约束、5 类图骨架范式、观感五条。**开工前先通读一遍。**

## ⛔ 分段写 HTML

单张图的 HTML 常 150–400 行。**不要一次性用 `write_file` 把整份 HTML 作为单个巨大参数写出**——过大参数会在传输中被截断导致反复失败（真实事故）。做法：`write_file` 写骨架（`<!DOCTYPE>` + `<style>` 变量与布局类 + 容器开头 + 占位标记），然后用 `replace_text` 分 2–3 段把节点/连线填进去、最后闭合标签。每段保持小。

## ⛔ 完成铁律

1. 规划清单里每一张流程/架构图都必须产出（`figures/html/*.html` 源 + 成功导出的 `figures/*.pdf`），少一张即失败。
2. 至少要有一张**端到端技术路线图**；复杂题再加算法流程图或数据管线图。
3. `render_html_pdf` 必须返回 `ok=true` 且 `bytes>0`。
4. **导出必须是单页**——LaTeX 只显示第一页，多页会被静默截断（见 Step 4）。
5. 收尾前跑完 Step 4 自检与 Step 5 对账，有 ❌ 必须修完再结束。

## 图名前缀与产物名（固定契约，下游按名对账）

| 用途 | HTML 源 | 导出 PDF |
|---|---|---|
| 技术路线图 | `figures/html/fig_roadmap.html` | `figures/fig_roadmap.pdf` |
| 求解流程图（每子问题一张） | `figures/html/fig_flow_q1.html`… | `figures/fig_flow_q1.pdf`… |
| 系统架构图 | `figures/html/fig_arch.html` | `figures/fig_arch.pdf` |
| 数据流水线 | `figures/html/fig_pipeline.html` | `figures/fig_pipeline.pdf` |
| 框架矩阵图 | `figures/html/fig_framework.html` | `figures/fig_framework.pdf` |

⛔ 一律 `fig_` 前缀。下游按前缀对账，**无前缀的图会被静默漏掉、不计数也不报警**；不要用 `image2`、`图2`、`chart1`、`示意图`。

## Step 0：恢复检查（断线重跑必读）

`list_files figures/**` 判断本步是否已部分完成：

- 已有部分 HTML + 对应 PDF → **接着补齐缺的**，不要从零重写。
- ⛔ **半完成检测**：有 `figures/html/xxx.html` 但没有 `figures/xxx.pdf` = "写了源没导出"，立刻 `render_html_pdf` 补导出（本步最典型的假完成）。
- 已有 `figures/manifest.json` → 读回来**合并更新**，不要覆盖（数据图条目是 `paper-figure` 写的，不能清掉）。

## Step 1：读规划 + 定全篇统一风格

1. 按存在性优先级选规划文档：`PROBLEM_ANALYSIS.md`（首选）→ `MODELING_REPORT.md` → `RESULTS.md`。用 `search_files`/`read_file_section` 取出**流程/架构图清单**。清单为空或无规划文档 → 兜底至少画 1 张 `fig_roadmap`。
2. 确认论文语言（中文赛项全中文标签，英文赛项全英文），全图一致。
3. **定一次风格，全篇共用**（这是"同篇统一、异篇各异"的关键）：
   - 按题目领域从参考文件的 4 套主题里**选一套**（工科/理论→slate，能源/环境→teal，经济/管理→amber，信息/通信→indigo）；
   - 定一组造型档次（圆角大小、连线是实线还是带虚线回环、节点是否带左侧强调条）；
   - ⛔ **全篇所有图共用同一套配色与造型**。**禁止逐图换配色、禁止用随机数/时间戳**——同一篇论文里图风格不统一会显得拼凑。

## Step 2：按逻辑从零设计每张图（⛔ 不是"套模板填字"）

**一次只画一张 → 导出 PDF → 质检 → 过了再画下一张。** 批量画完再统一检，出错很难定位。

对清单里每张图，按顺序做：

**① 先用一句话说清这张图的逻辑流向**，再据此定骨架：

| 逻辑类型 | 必须画出的结构 | 可选等价骨架（挑最贴合的） |
|---|---|---|
| 线性推进 | 顺序串联 | 纵向主干 / 横向流水线 |
| 迭代收敛 | **必须画循环回环**（⛔ 用 `.loop-note` 虚边卡片而非折回箭头，见参考文件） | 纵向主干带 loop-note / 环形 |
| 并行分支 | **必须画分叉与汇合** | 分叉后并排 / 泳道分区 |
| 条件判断 | **圆角矩形 + 出口文字**（⛔ 禁旋转正方形/CSS旋转菱形——旋转正方形布局盒仍是正方形，四角压住邻居，是遮挡问题头号来源） | .branch + 左/右出口标签 |
| 分层架构 | 层次堆叠 + 层间贯通箭头 | 骨架A（分层+侧栏）/ 模块 grid 平铺 |
| 多维对比 | 维度 × 方案交叉 | 骨架C（泳道）/ grid 矩阵表 |
| 核心辐射 | 中心节点 + 卫星节点 | 骨架B（3×3放射） |

⛔ **铁律：骨架必须服从真实逻辑。** 迭代题必须画出循环、并行题必须画出分叉——**绝不为了"换个样子"而选不贴合逻辑的骨架**。不同子问题逻辑不同，图就该长得不同。

**② 节点必须填这道题特有的真实实体**（这是"有内核"和"通用空壳"的分水岭）：

- ✅ 写论文实际用的模型名/算法名/判据/变量（如"NSGA-II 多目标求解""残差 < 1e-6 收敛判定""按 sheet 合并 12 个月工况表"）；
- ❌ 不写"数据预处理""建立模型""求解优化""结果分析"这类放到任何论文都成立的通用空词；
- ⛔ 还要把方法**真实存在的非平凡结构**挖出来画上:校验回调、假设分支、收敛回环、多方法比选、异常兜底。只画一条直线的流程图等于没有信息量。

**③ 遵守 CSS 硬约束**（详见参考文件，这里是最关键的几条——⛔ 这四条是历史上最常见的翻车原因）：

- `html, body, .fig` 的 `background` **必须 `transparent`**（⛔ 不能是 `#fff` 或任何实色——哪怕近白也会在论文浅灰底上留白色方块边界）；`html,body` `width:fit-content; height:fit-content; margin:0`。
- **字体顺序**：西文字体必须排在中文之前（`"Segoe UI","Helvetica Neue",Arial,"Microsoft YaHei","Noto Sans SC"`）；中文字体放前面会导致英文/数字字形显廉价。同时加 `font-variant-numeric:tabular-nums`（数字列自动等宽对齐）。
- **⛔ 阶段头/段落头禁用彩色实底+白字**（`background:var(--accent); color:#fff`）——这是"太像 PPT"的根源；改用 `background:#ececec; color:#1a1a1a` 灰阶浅底深字；唯一焦点节点用 `background:var(--accent-bg); border:2px solid var(--accent); color:#1a1a1a`（全图只此一个）。
- **只用 flex / grid 自动布局，⛔ 禁止 `position:absolute` 定坐标**。绝对定位是"文字重叠/越出画布/被裁切"的头号成因。
- 单文件自包含：样式写进 `<style>`。⛔ 禁止外链脚本/远程字体/CDN/第三方 iframe。
- **图内不写主标题**（标题由论文 `\caption{}` 给）。
- **LaTeX include 必须同时限 width 与 height**（⛔ 只限 width 不限 height 是流程图占满整页的根因）：`\includegraphics[width=0.9\textwidth,height=0.55\textheight,keepaspectratio]{...}`；具体数值见参考文件四、"LaTeX 引入尺寸"表。
- 字重层级（字号只分三档，靠字重拉层次而非字号跳变）：焦点 `font-weight:700` · 主节点名称 `600` · 普通正文 `500` · 副标题注释 `400 + color:var(--c-muted)`。

**④ 公式直接写标准 LaTeX**:行内 `$...$` 或 `\(...\)`，行间 `$$...$$` 或 `\[...\]`。渲染引擎会在导出前**自动内联 MathJax** 排成矢量公式，**你无需、也不要引入任何数学库/CDN**。中文正常写在节点文字里，⛔ 不要把中文塞进 `$...$`。

**⑤ 参考文件只在卡住时看**:正常流程按上面的逻辑自主设计;连续几轮自检都改不好时，才去 `read_file` 参考文件里的骨架范式找思路。

## Step 3：导出矢量 PDF

`render_html_pdf(html="figures/html/fig_xxx.html", out="figures/fig_xxx.pdf")`。

- 返回 `ok=false` → 按 `error` 修 HTML 再重渲。
- 返回 `ok=true` 但 `bytes` 极小 → 大概率是空画布/内容没渲染出来，去查 `.fig` 是否有内容、是否 `display:inline-block`。

## Step 4：质检 + 自修复循环（⛔ 每张必做，最多 3 轮）

我们没有质检脚本，所以你必须用**渲染看图**替代，每张图都做：

**① 单页检查（最关键）**:LaTeX 只显示 PDF 第一页，**多页会被静默截断**——图后半截直接消失且不报错。检法:`render_document_page(path=<pdf>, page=2, dpi=150)`。
- **报错"page out of range" = 单页 = 通过**（这是你要的结果）；
- **成功渲染出第 2 页 = 多页 = FAIL,必须修**:精简节点文字/减少条目/调窄 `.fig` 宽度让内容更紧凑;实在放不下就**拆成两张图**。改完回 Step 3 重导。

**② 视觉检查**:`render_document_page(path=<pdf>, dpi=200)` 亲眼看图，逐条判断:

- 文字是否溢出节点框或被裁切（节点 `width`/`min-width` 太窄、文字太长、`overflow:hidden` 切掉）;
- 是否有元素跑到画布外（几乎总是因为误用了 `position:absolute`）;
- 两块文字是否几何相交、互相压盖（absolute 撞车、负 margin、回边/侧栏占位算错——**带回环的迭代流程图最容易犯**）;
- 中文是否乱码方框;连线箭头指向是否清楚、是否交叉杂乱;
- **字号在 `width=\linewidth` 缩放后是否可读**——画布越宽，缩放后字越小。

**③ 视觉平衡**:`render_html_pdf` 是零边距整页截取，**画布多大 PDF 就多大**，画布里的空白会原样带进论文并在 `width=\linewidth` 下把图压小。因此:
- **画布尺寸贴合内容**:靠 `width:fit-content` 自适应，不要死写 `height:900px` 却只在顶部排节点;四周留**均匀小边距**（24–40px），不留大片空白或整条空白带。
- **节点铺满、分布均匀**:行距列距一致，充分利用横向与纵向空间;避免全挤在一角/一边/只占顶部。多列流程让各列高度接近、重心居中。
- **宽高比适配版面**:总流程/技术路线图适合较宽横向比例（约 4:3～16:9）但**纵向要被内容填满**;天然竖向长链就用竖高画布，不要把竖内容塞进宽画布顶部。

**④ 观感提升**（出图前逐条过）：字重层次（见③约束中的层级表）、语义连线（主流程线用灰色 `var(--c-line)`，回环/否分支用 `var(--accent)` 虚线，让读者一眼分清主干与旁路）、副标题密度（节点除名字外再加一行 ≤12 字的关键限定，方法名/判据/单位）、**唯一焦点**（全图只有一个 `var(--accent-bg)` 浅底+accent 边框节点；⛔ 禁止用彩色实底反白字）、低饱和（accent 只染 ≤15% 面积）。

任一项不合格 → 改 HTML → 回 Step 3 重导 → 重检。3 轮仍不行 → **简化该图**（减节点/拆两张/换更简单骨架），并在 `FIGURE_MANIFEST.md` 注明简化原因。

## Step 5：登记 + 收尾自检

**`figures/latex_includes.tex`**:每张图追加 `\includegraphics` 引用。流程/架构图用 `width=\linewidth`（占满页宽 + `keepaspectratio`，不要套 0.8、不要强制高度）。

**`figures/FIGURE_MANIFEST.md`**:逐图记录 `导出 PDF | 源 HTML | 图型 | 表达的流程/结构 | 对应论文章节 | 内容核对结果`（做过简化就注明原因）。

**`figures/manifest.json`**（**合并更新**不要覆盖）:每项含稳定 `figure_id`、`kind=flow`、导出 `files`（矢量 PDF）、正文 `labels`、**实际存在的** `editable_source`（对应 `figures/html/*.html`）。⛔ 不得登记 `kind=data`，也不得用流程图顶替数据图配额（数据图配额以交付 brief 的 `min_figures` 为准，由 `paper-figure` 负责）。

**收尾自检清单（有 ❌ 必须修完再结束）**：

- [ ] 规划清单里每张图都有 HTML 源 **且**有成功导出的 PDF（`list_files figures/html/*.html` 与 `figures/*.pdf` 对照）。
- [ ] 每个 `render_html_pdf` 都 `ok=true` 且 `bytes>0`；没有"写了源没导出"的残留。
- [ ] 至少一张端到端技术路线图。
- [ ] **每张 PDF 都验证过是单页**（`page=2` 渲染报 out of range）。
- [ ] 每张图都用 `render_document_page(dpi=200)` **亲眼看过**：无文字溢出/越界/重叠，中文不是方框，成品尺寸下字号可读，画面均衡充盈。
- [ ] 全篇配色/造型统一（同一套主题），未逐图乱换。
- [ ] 节点写的是本题真实方法/模型/判据，没有"数据预处理/建立模型"这类通用空词。
- [ ] HTML 全部自包含、无外链、无 `position:absolute`。
- [ ] 三个登记文件与实际产出**完全一致**（无登记了却不存在的图，无产出了却没登记的图）。

## 文字规范（图内所有可见文字）

图中所有可见文字（节点、连线标注、图例、副标题）必须是**面向读者的学术表达**，如同人工完成：**不得出现任何暴露 AI、自动化、工作流、子智能体、agent、模型代劳的字样**（如"AI生成""子智能体""工作流""自动"等一律禁止）。只描述建模流程、算法与数据处理本身。
