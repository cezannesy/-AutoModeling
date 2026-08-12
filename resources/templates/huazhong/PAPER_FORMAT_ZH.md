# 论文格式手册（中文·cumcmthesis 模板）

> 只读参考手册。写作时按需查阅；它规定“论文长什么样”，不改变本工作流的硬门禁（图/表数量、页数配额、引用真实性、编译合规）。冲突时以本工作流的确定性门禁为准。

## 0. 通用排版铁律

- 正文一律自然段落，**禁止分点符号**（`1. 2. 3.`、`● ○`、itemize 除“模型假设/模型评价”两处外均不用）。
- **禁止正文加粗**：`\textbf` 只允许出现在①摘要中的“针对问题X：”②问题重述中的“问题N：”③模型评价的“优点N：/缺点N：”。
- **数据图**（matplotlib 等统计图）宽 `0.8\textwidth`；**流程图/架构图/技术路线图**（HTML 或 TikZ，通常横向 16:9）用 `width=\linewidth`（占满正文宽、`keepaspectratio`），**不要**给流程图套 `0.8\textwidth` 或强制高度，否则会被压小、两侧留白。表宽 `\textwidth`。图、表**必须**在正文被引用（“如图~\ref{}~所示”“如表~\ref{}~所示”）。
- 图、表的标题/caption/坐标轴/图例**全中文**。图不画 `set_title()`，标题交给 `\caption{}`。
- 章与章、节与节之间**一律不加 `\newpage`**，内容自然接续（摘要页除外，主文件已处理）。
- 表格格子文字**一行显示，不换行**。
- **不使用目录**：全文**禁止 `\tableofcontents`**，也不手写“目录”页。摘要之后直接进入正文章节。
- **图注/表注必须干净**：`\caption{}` 只写中文标题本身（如“候选方案造价分布”），**禁止**在标题里写图件编号、来源、可编辑源、文件名等括注（例如 `（图件编号：F06；来源：图形清单；可编辑源：figures/html/...html）` 一律不允许）。这些登记信息只放 `figures/manifest.json`，不进论文。
- **正文禁止任何文件链接/路径**：正文、图注、表注中不得出现 `figures/...`、`code/...`、`results/...`、`.html`、`.pdf`、URL 等文件路径或链接；引用图表只用 `图~\ref{}` / `表~\ref{}`。
- 全文文字面向评委，读起来是人写的：**不得出现暴露 AI/自动化/工作流/子智能体的字样**（与 comp-paper-zh 主技能一致）。

## 1. 与本工作流约束的对齐（重要）

- **图表数量**：本手册建议“每问 4–6 张数据图”，同时**必须满足本工作流的 `min_figures`/`min_tables` 硬门禁**（正文数据图 ≥ 该配额、有效数据表 ≥ 该配额，且各带题注/单位或 N/A/来源/标签/正文回引）。两者取并集：先达标配额，再按每问 4–6 充实。
- **正文页数**：以本次运行交付配额 brief 给出的页数区间为准（附录不计）；本手册不设死页数。
- **摘要**：额外硬约束——**必须 1 页、总字数 ≤ 900 字**（见 §3）。
- **参考文献**：**5–8 条**，优先与题目方法/领域相关的**中文文献**，不为凑数堆砌；赛题题面文件本身不作为参考文献（见 §12）。
- 写作阶段**不编译**；统一编译、页面分类、溢出/缺字/引用检查由后续 comp-compile 步骤执行。

## 2. 主文件 论文.tex / main.tex 结构

```latex
\PassOptionsToPackage{quiet}{xeCJK}
\documentclass[withoutpreface,bwprint]{cumcmthesis}
\usepackage{etoolbox}
\usepackage{ctex}
\BeforeBeginEnvironment{tabular}{\zihao{-5}}
\usepackage[framemethod=TikZ]{mdframed}
\usepackage{url}\usepackage{array}\usepackage{tabularx}\usepackage{longtable}
\newcolumntype{C}{>{\centering\arraybackslash}X}
\renewcommand{\textbf}[1]{{\song\bfseries #1}}
% 竞赛专属常用宏包（cumcmthesis 未内置，加载安全、强烈建议）：
\usepackage{algorithm2e}          % 伪代码/算法环境（建模论文几乎必用）
\usepackage[section]{placeins}    % 每节末 \FloatBarrier，图表不越节乱漂
\usepackage{needspace}            % 防标题孤行落在页脚（\needspace{4\baselineskip}）
\usepackage{tikz}
\usetikzlibrary{arrows.meta,positioning,shapes.geometric,fit,calc}  % 画真正的流程图/架构图
\tikzset{
  box/.style={rectangle, draw, minimum width=3.2cm, minimum height=0.9cm, align=center},
  arrow/.style={thick, -{Stealth}}
}
\title{论文标题}
\begin{document}
\maketitle\thispagestyle{empty}
% 摘要 → 各章节 \input，或单文件顺序书写（不写目录，禁止 \tableofcontents）
\end{document}
```

> **宏包加载规则（避免 option clash 编译错误）**：`cumcmthesis.cls` **已内置** `amsmath`、`graphicx`、`booktabs`、`listings`、`hyperref`、`tabularx`、`longtable`、`caption`/`subcaption`、`tikz`、`float`——这些**不要**再带选项重复 `\usepackage`（无选项重载是安全空操作，带冲突选项会报错）。类**未**内置、可安全新增的竞赛常用件：`algorithm2e`（伪代码）、`placeins`（`[section]` 浮动屏障）、`needspace`（防孤行）、`mdframed`（TikZ 边框盒）、以及扩展的 `\usetikzlibrary` 库。代码高亮直接用类内置的 `listings`（`\lstset{language=Python,basicstyle=\small\ttfamily,breaklines=true,frame=single,numbers=left,numberstyle=\tiny}`），上标引用用类已定义的 `\upcite{}`。

章节顺序：摘要 → 引言 → 总体分析 → 模型假设 → 符号说明 → 模型的建立与求解（逐问）→ 模型检验 → 模型评价 → 模型改进与推广 → 参考文献 → 附录。**不设目录页。**
（本工作流可用单一 `main.tex`，也可把长章节拆入 `paper/sections/**` 再 `\input`；`main.tex` 必须是完整入口。）

## 3. 摘要（硬约束：1 页、≤900 字）

- 结构：开头段（≤30字，一句话点题）→ 逐问段（每问一段，`\textbf{针对问题X：}` 开头）→ 结尾段（≤20字）→ `\keywords{...}`（5–6 个，中文分号隔开）。
- 逐问段按类型弹性分配字数（扣除头尾约 850 字在各问间分配）：建模求解型 ≈30–35%，数据分析型 ≈20–25%，建议总结型 ≈10–15%。
- 三种逐问模板（对号入座，`【】`替换为实际内容）：
  - **有数据**：`\textbf{针对问题X：}本问是【类型】问题，需【要求】。首先，对附件数据预处理，提取【特征】。接着，【筛选/降维/参数】。然后，采取【模型】进行【求解】。最后，【对比/验证】，给出【输出】。结果显示，\textbf{【数值结果】}，模型有效地【评价】。`
  - **无数据**：`\textbf{针对问题X：}本问是【类型】问题，需【要求】。首先，分析【机理/目标约束】，建立【方程/优化模型】。接着，设定【参数/初始条件】。然后，通过【数值方法/求解算法】求解，得到【结果】。结果显示，\textbf{【数值结果】}，模型有效地【评价】。`
  - **建议型**：`\textbf{针对问题X：}本问是建议总结问题，需【要求】。基于前文分析，从【角度1】【角度2】出发，给出【N】条建议。核心结论为\textbf{【要点】}。`
- 摘要内**禁止**公式、模型检验、超字数、末尾 `\newpage`。

## 4. 引言

- 问题背景：文字 2–3 段（宏观背景→来源/原因→当前困境→解决渴求），不分点。
- 问题重述：每问 `\textbf{问题N：}` 一行本质缩写，删背景，不加分点符号。

## 5. 总体分析

三段式：第1段一句话总体表达；第2段“针对问题X建立了XX来解决XX”逐问串联；第3段总结各问递进关系。**不画流程图**。

## 6. 模型假设

两段式：首句“为简化问题，本文做出以下假设：”；随后 itemize，每条 `\textbf{假设N：}`，≤2行，数量≈问题数。

## 7. 符号说明 —— 全论文表格统一模板（longtable）

**全论文所有表格（符号说明、算法对比、预处理对比、结果、检验……）统一用 `longtable` + `>{\centering\arraybackslash}p{}`，总宽 `\textwidth`，禁用裸 `tabular`/`tabularx` 手写表。**

```latex
\begin{longtable}{>{\centering\arraybackslash}p{0.18\textwidth}>{\centering\arraybackslash}p{0.78\textwidth}}
  \caption{表名（中文）}
  \label{tab:标签} \\
  \toprule 列1 & 列2 \\ \midrule \endfirsthead
  \caption{表名（续）} \\ \toprule 列1 & 列2 \\ \midrule \endhead
  \bottomrule \endfoot
  内容 & ... \\
\end{longtable}
```

铁律：`\caption{}` 单独一行、`\label{} \\` 紧跟其后；`\\` 只写在 `\label` 行末与各数据行末；所有列必须 `>{\centering\arraybackslash}`，否则 `Misplaced \noalign`。

**列宽公式（强制）**：各 `p{比例\textwidth}` 的比例总和 = **1.04 − 0.04 × N**（N=列数）。示例：2列0.96(`0.18+0.78`)、3列0.92(`0.16+0.16+0.60`)、4列0.88、5列0.84、6列0.80……左侧标签列取窄值，其余据最长内容微调，但总和须等于该值。

## 8. 模型的建立与求解（每问）

每问拆为“分析与准备”“建模与求解”两部分（长时可拆入 `paper/sections/`，短时同文件顺序书写；建模与求解**必须在一起**，求解大量引用建立处的公式/变量）。

### 8.1 分析与准备（含流程图 + 模型准备）

具体分析三段式：①针对问题X+类型+大致方法；②首先…接着…然后…最后…串联完整步骤；③“具体分析流程如图~\ref{}~所示”。**不讲检验、不讲结果**（还没求解）。

流程图固定 9 框模板（逐字复制，只改 `{}` 内文字，每框≤7字；label 中 `analysisX_flow` 的 X 换成问题序号）：

```latex
\begin{figure}[ht]\begin{center}
\begin{tikzpicture}[x=1cm, y=0.7cm]
  \node[box] (n11) at (0,0) {...};  \node[box] (n12) at (5,0) {...};  \node[box] (n13) at (10,0) {...};
  \node[box] (n22) at (5,-3) {...}; \node[box] (n21) at (0,-3) {...}; \node[box] (n23) at (10,-3) {...};
  \node[box] (n31) at (0,-6) {...}; \node[box] (n32) at (5,-6) {...}; \node[box] (n33) at (10,-6) {...};
  \draw[arrow] (n11)--(n12); \draw[arrow] (n12)--(n13); \draw[arrow] (n23)--(n22); \draw[arrow] (n22)--(n21);
  \draw[arrow] (n13)--++(0,-1.0)-|(n23); \draw[arrow] (n21)--(n31); \draw[arrow] (n31)--(n32); \draw[arrow] (n32)--(n33);
\end{tikzpicture}
\caption{问题X分析流程图}\label{fig:analysisX_flow}
\end{center}\end{figure}
```

模型准备：数据预处理（仅问题1，五段：原因→理解提取→步骤(清洗/归一化写公式)→前后统计量对比→总结）；算法选择（问题1必写，五部分：本质定性→候选算法+评估维度→longtable 对比表(具体算法名+优/良/中/差)→分析对比→总结引出）。

### 8.2 建模与求解

模型建立三段式：①开篇引文“针对问题X，本节从XX角度建立XX模型…具体过程如下”；②按 `\textbf{步骤N：标题}` 编号推导，每步至少 6–7 个公式（`equation` 环境，不跳步），公式间用“将式(X)代入式(Y)可得”等文字串联，每公式后紧跟变量说明段“其中，$X$表示…”；③总结桥接到求解。优化类须含目标函数+决策变量+约束条件三要素，公式完整写出不可用文字概括。

模型求解：引文→表/图→分析。数据结果用表格突出，趋势/对比用图展示。

## 9. 模型检验与分析

开头引文→二级标题分类→文字→表/图→分析。含**误差分析**（优先5折交叉验证）+**灵敏度分析**（改输入/参数看输出）。结果优先表格。模板不适配时按题目实际组织，但保持“文字引入+表格结果+文字总结”。

## 10. 模型评价

itemize：优点4条 + 缺点2条（按模型不按问题，优点多于缺点），`\textbf{优点N：}`/`\textbf{缺点N：}`，每条≤3行。

## 11. 模型改进与推广

各一段自然段落，不分点。

## 12. 参考文献

- **5–8 条**，优先与题目方法/领域相关的**中文文献**；只用 `scholar_search` 返回并进入引用账本的记录；**赛题题面文件不作为参考文献**。
- GB/T 7714-2015 格式，纯文本一行写完，禁 `\emph/\textbf/\textit/\underline`，删 DOI。
- 每条 `\bibitem{标签}`（`作者姓氏+年份+关键词`）必须在正文被 `\cite{}` 引用；正文无引用的删掉。引用位置：引言（领域背景）、模型建立（方法原始文献）、求解（算法文献）、检验（对比方法）。

## 13. 附录（附录页不计入正文页数）

附录用 `\appendix` 开始。附录内容不计入正文页数配额，可放心把**主要问题的求解代码**完整贴入。

**附录第一页：支撑材料说明表（必写，放在所有代码之前）。** 用统一 `longtable` 两列（文件名 / 作用），逐行说明本论文所依托的主要支撑文件——**包含**各子问题的核心求解代码（如 `q1.py`…`qN.py`、`main.py`、`common.py`）与关键结果数据表（如 `all_results.json` 及导出的结果数据）；**不包含**论文本身（`main.tex` 等）与各类绘图/图表生成代码（`generate_figures.py`、`figures/html/*` 等绘图脚本一律不列）。表中只写文件名与其作用，不写运行环境/硬件环境/路径。

```latex
\appendix
\begin{longtable}{>{\centering\arraybackslash}p{0.30\textwidth}>{\centering\arraybackslash}p{0.66\textwidth}}
  \caption{支撑材料说明}\label{tab:appendix_support} \\
  \toprule 文件 & 作用 \\ \midrule \endfirsthead
  \caption{支撑材料说明（续）} \\ \toprule 文件 & 作用 \\ \midrule \endhead
  \bottomrule \endfoot
  main.py & 编排入口：调用各问模块并汇总最终结果 \\
  q1.py & 问题一求解：（一句话说明模型与方法） \\
  q2.py & 问题二求解：…… \\
  all\_results.json & 各问最优解、候选与关键指标数据 \\
\end{longtable}
```

**其后：主要问题求解代码。** 按问顺序贴入各问核心代码，用可自动换行的 `listings` 配置（见 comp-paper-zh 主技能：`breaklines=true`、`columns=fullflexible`、字号 ≤ `\footnotesize`）。**只贴求解代码，不贴绘图代码**。每段代码前用一行小标题说明对应问题。

