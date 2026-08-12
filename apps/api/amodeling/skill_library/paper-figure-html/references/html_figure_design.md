# HTML 流程图设计参考（配色主题 + 骨架 + 硬约束）

本文件是 `paper-figure-html` 的按需参考：**4 套学术配色主题**、**5 类图的骨架范式**、**必须遵守的 CSS 硬约束**。

正常流程你应当**按图的真实逻辑从零设计** HTML/CSS，本文件用于取配色变量与确认骨架/约束，不是"填模板"。

---

## 一、配色核心原则：灰阶主导，≤15% accent

⛔ **最常见的"太像 PPT"根源**：强调色涂了整个段落头、多个节点的实底、箭头——全图颜色太多太鲜艳，学术观感极差。

**正确做法**：节点主体以**黑白灰**为主，`--accent` 彩色只落在 ≤15% 面积的三个位置：
1. **唯一焦点节点**的轻浅底（`--accent-bg`）+ 2px `--accent` 边框（全图只此一个）
2. **语义连线**：回环/否分支线用 `--accent` 虚线，主流程线用灰色
3. **分类描边**（仅有类型区分需求时）

⛔ `background:var(--accent); color:#fff` **实底+反白字一律禁止**，包括 `.stage-head`。

### 4 套主题（按题目领域选一套，全篇统一）

用法：在根容器上加 `class="theme-XXX"`，并把对应变量块**内联进 HTML 的 `<style>`**（单文件自包含，禁止外链本文件）。

| 主题 | 色感 | 适用领域 |
|---|---|---|
| `theme-slate` | 素灰蓝，沉稳不鲜艳 | 默认 / 工科 / 理论建模 |
| `theme-teal` | 沉稳青绿 | 能源 / 环境 / 生态 |
| `theme-amber` | 暖棕橙 | 经济 / 管理 / 社科 |
| `theme-indigo` | 冷靛蓝 | 信息 / 通信 / 计算机 |

变量说明（灰阶主导架构）：
- `--accent` 强调色（**≤15% 面积**：唯一焦点边框、语义分支线、循环回环边）
- `--accent-bg` 唯一焦点节点浅底（`hsl(H, 40%, 95%)` 风格）
- `--c-border` 通用灰色边框
- `--c-node-bg` 普通节点底色（`#f4f4f4` 浅灰或 `#ffffff`）
- `--c-bg2` 泳道/分区填充（比节点稍深的灰，如 `#ececec`）
- `--c-line` 主流程连线（无色相灰，如 `#c9c9c9`）
- `--c-text` 正文色（近黑 `#1a1a1a`，打印友好）
- `--c-muted` 次要文字/注释（中灰 `#6b6b6b`）

```css
/* 素灰蓝 —— 默认 / 工科 / 理论建模 */
.theme-slate {
  --accent:    hsl(210, 42%, 45%);   /* 用于唯一焦点边、语义线 */
  --accent-bg: hsl(210, 40%, 95%);   /* 唯一焦点节点浅底 */
  --c-border:  #9db0c4;
  --c-node-bg: #f4f4f4;
  --c-bg2:     #ececec;
  --c-line:    #c9c9c9;
  --c-text:    #1a1a1a;
  --c-muted:   #6b6b6b;
}

/* 沉稳青绿 —— 能源 / 环境 / 生态 */
.theme-teal {
  --accent:    hsl(174, 42%, 38%);
  --accent-bg: hsl(174, 40%, 94%);
  --c-border:  #8fb5af;
  --c-node-bg: #f4f4f4;
  --c-bg2:     #ececec;
  --c-line:    #c9c9c9;
  --c-text:    #1a1a1a;
  --c-muted:   #6b6b6b;
}

/* 暖棕橙 —— 经济 / 管理 / 社科 */
.theme-amber {
  --accent:    hsl(28, 42%, 50%);
  --accent-bg: hsl(28, 40%, 95%);
  --c-border:  #cbb09a;
  --c-node-bg: #f4f4f4;
  --c-bg2:     #ececec;
  --c-line:    #c9c9c9;
  --c-text:    #1a1a1a;
  --c-muted:   #6b6b6b;
}

/* 冷靛蓝 —— 信息 / 通信 / 计算机 */
.theme-indigo {
  --accent:    hsl(232, 42%, 50%);
  --accent-bg: hsl(232, 40%, 95%);
  --c-border:  #a6adcf;
  --c-node-bg: #f4f4f4;
  --c-bg2:     #ececec;
  --c-line:    #c9c9c9;
  --c-text:    #1a1a1a;
  --c-muted:   #6b6b6b;
}
```

---

## 二、CSS 硬约束（违反会导致出图翻车）

```css
/* 关键：让页面尺寸 = 内容尺寸，导出才是单页无白边 */
html, body { margin: 0; padding: 0; width: fit-content; height: fit-content; background: transparent; }
.fig, .fig * {
  font-family: "Segoe UI", "Helvetica Neue", Helvetica, Arial, "Microsoft YaHei", "Noto Sans SC", sans-serif;
  font-variant-numeric: tabular-nums;   /* 参数/数字列自动等宽对齐，顶刊配图高级细节 */
  -webkit-font-smoothing: antialiased;
}
.fig {
  width: fit-content; height: fit-content;
  display: inline-block;
  padding: 34px 46px;          /* 四周均匀小边距 */
  background: transparent;     /* ⛔ 必须透明，哪怕近白 #fff/#fafafa 也不行——图有白底放到浅灰底论文页面会露出白色方块边界 */
  color: var(--c-text);
}
```

1. **根容器 + `html` + `body` 全部 `width:fit-content; height:fit-content; background:transparent`**——这是"单页、无白边、真矢量"的前提。⛔ `background:#fff` 或任何非透明颜色会在论文的浅灰/米白底上留白色方块边界，哪怕颜色接近白也不行。
2. **只用 flex / grid 自动布局**，⛔ **禁止 `position:absolute` 定坐标**。绝对定位是"文字重叠 / 越出画布 / 被裁切"三类翻车的头号成因；用 flex/grid 时这些几何问题几乎不可能发生。
3. **单文件自包含**：样式写在 `<style>` 里。⛔ 禁止外链脚本/远程字体/CDN/第三方 iframe（离线渲染环境会禁用，图会崩）。连线用**相邻元素的边框/背景条**表达流向，或在 flex/grid 正常流里插入固定高度的 `<svg>`；⛔ 不要绝对定位覆盖 SVG 做连线。
4. **图内不写主标题**——标题由论文 `\caption{}` 给，图里再写一遍就重复。
5. **宽高比 ≤ 8:1**，且必须单页（见下）。
6. **中文直接写在节点文字里**（系统雅黑渲染）；公式写标准 LaTeX，⛔ 不要把中文塞进 `$...$`。

---

## 三、5 类图的骨架范式

产物文件名是**固定契约**（下游按名对账，不能改）；内部结构你按逻辑自由设计。

| 用途 | 文件名 | 骨架要点 |
|---|---|---|
| 技术路线图（阶段推进/时间轴） | `fig_roadmap.html` | 阶段卡片顺序推进；可纵向主干或横向时间轴。每阶段：阶段头（**灰阶浅底 + 深字**，见禁令）+ 要点列表；`width:\textwidth; height≤0.7\textheight` |
| 求解流程图（每子问题一张） | `fig_flow_q1.html`… | 必须体现真实控制流：条件判断用**圆角矩形 + 左/右出口文字**（⛔ 禁旋转正方形，会压住邻居）、并行分叉与汇合、循环回环用 `.loop-note` 卡片（见下）；`width:0.82\textwidth; height≤0.55\textheight` |
| 系统架构图（分层/模块） | `fig_arch.html` | 分层横向堆叠，层内模块 grid 平铺；层间大箭头贯通；`width:0.9\textwidth; height≤0.65\textheight` |
| 数据流水线（横向数据流） | `fig_pipeline.html` | 横向多阶段串联，每阶段下方挂方法/工具小标；阶段过多时换行成两排；`width:\textwidth; height≤0.55\textheight` |
| 框架矩阵图（方法对比/多维） | `fig_framework.html` | CSS grid 做维度 × 方案交叉表；表头**灰阶浅底**，单元格放判据/取值；`width:0.9\textwidth; height≤0.55\textheight` |

**骨架用 flex/grid 的常用写法**：

```css
/* 禁令速记 ——
   ⛔ html/body/.fig: background 不能是任何实色（哪怕 #fff），必须 transparent
   ⛔ .stage-head 等段落头：background:var(--c-primary); color:#fff 全彩实底+白字禁用；改用灰阶浅底+深字，焦点唯一时才用 --accent-bg 浅底+--accent 边
   ⛔ 条件判断：禁用 transform:rotate(45deg) 旋转正方形，布局盒仍是正方形压住邻居；改用圆角矩形+出口文字
   ⛔ 循环回环：HTML 画不了折回箭头，改用 .loop-note 虚边卡片
   ⛔ 字体顺序：中文字体必须放在西文字体之后
*/

.row   { display:flex; gap:18px; align-items:stretch; }        /* 同层并排 */
.col   { display:flex; flex-direction:column; gap:14px; }      /* 纵向主干 */
.grid  { display:grid; grid-template-columns:repeat(3,1fr); gap:16px; }  /* 模块平铺 */
.node  { border:1px solid var(--c-border); border-radius:8px;
         background:var(--c-node-bg); padding:10px 14px; }

/* 阶段头——灰阶浅底+深字（⛔ 禁彩色实底+白字） */
.stage-head { background:#ececec; color:#1a1a1a;
              font-weight:700; padding:8px 14px; border-radius:8px 8px 0 0; }

/* 唯一焦点节点——只允许全图一个用 accent */
.focus { background:var(--accent-bg); border:2px solid var(--accent);
         color:#1a1a1a; border-radius:8px; padding:10px 14px; font-weight:700; }

/* 条件判断——圆角矩形 + 文字出口，⛔ 禁旋转正方形 */
.decision { background:#f5f0e8; border:1.5px solid #b0a080; border-radius:8px;
            padding:8px 14px; font-size:12px; font-weight:600; color:#1a1a1a; }
.branch   { display:flex; gap:40px; align-items:flex-start; }
.branch-label { font-size:11px; color:#6b6b6b; font-weight:600; text-align:center; }

/* 连接箭头——CSS 竖向直线，⛔ 禁绝对定位的 SVG 覆盖 */
.arrow { width:2px; height:26px; background:var(--c-line); position:relative;
         margin:1px auto; flex:none; }
.arrow::after { content:''; position:absolute; left:50%; bottom:-1px;
                transform:translateX(-50%);
                border-left:5px solid transparent; border-right:5px solid transparent;
                border-top:8px solid var(--c-line); }

/* 循环/收敛回环——虚边卡片，⛔ 不用折回箭头（HTML 无法干净绘制） */
.loop-note { background:var(--c-node-bg); border:1.5px dashed var(--accent);
             border-radius:8px; padding:8px 16px; font-size:13px;
             color:var(--accent); font-weight:600; text-align:center; }
/* 内容写：↺ 不满足→返回步骤X重算 */
```

**字重层级**（字号只分三档，用字重拉层次而非字号跳变）：
- 焦点/阶段头：`font-weight:700`
- 主节点名称：`font-weight:600`
- 普通节点正文：`font-weight:500`
- 副标题/注释：`font-weight:400; color:var(--c-muted)`

**连线规则**：优先用 `.arrow` 相邻元素的 CSS 直线；若需横向连线，在 flex/grid 正常流里夹一段固定尺寸 `<svg>`（`overflow:visible`，用 `line`/`path` 元素），⛔ 不要绝对定位覆盖 SVG。

---

## 四、LaTeX 引入尺寸（硬性约束）

⛔ **`\textwidth` 不限高度是流程图占满页面的头号原因**。所有图必须同时声明 width 与 height 上限：

```latex
\includegraphics[width=\textwidth,height=0.7\textheight,keepaspectratio]{figures/html/fig_roadmap.pdf}
```

| 图类型 | width | height 上限 |
|---|---|---|
| 技术路线图 | `\textwidth` | `0.7\textheight` |
| 数据流水线 | `\textwidth` | `0.55\textheight` |
| 系统架构图 | `0.9\textwidth` | `0.65\textheight` |
| 求解流程图 | `0.82\textwidth` | `0.55\textheight` |
| 框架矩阵图 | `0.9\textwidth` | `0.55\textheight` |

目标宽高比 4:3 ～ 16:9，不允许接近 1:1.5（瘦高图占满页）。`keepaspectratio` 必加。

---

## 五、三种 CSS 骨架（按图逻辑选）

```css
/* ── 骨架 A：分层架构 + 贯穿侧栏 ── */
.fig{ display:flex; flex-direction:row; align-items:stretch; gap:14px }
.stack { display:flex; flex-direction:column; gap:0 }
.layer { background:#ececec; border:1.1px solid #c9c9c9; border-radius:8px;
         padding:11px 14px; display:flex; align-items:center; gap:14px }
.layer .lname { writing-mode:vertical-rl; font-size:11px; font-weight:700;
                color:#1a1a1a; letter-spacing:2px; white-space:nowrap }
.side{ background:var(--accent-bg); border:1.1px solid var(--accent);
       border-radius:8px; padding:12px; display:flex; flex-direction:column;
       align-items:center; justify-content:center; gap:11px; align-self:stretch }

/* ── 骨架 B：放射中心 3×3 ── */
.grid3 { display:grid; grid-template-columns:repeat(3,150px);
         grid-template-rows:repeat(3,auto); gap:20px 26px;
         align-items:center; justify-items:center }
.core { grid-column:2; grid-row:2; background:var(--accent-bg); color:#1a1a1a;
        border:2px solid var(--accent); border-radius:10px;
        padding:16px 14px; font-weight:700 }
.sat { background:#f4f4f4; border:1px solid #c9c9c9; color:#1a1a1a }

/* ── 骨架 C：泳道分区 ── */
.zone { background:#ececec; border:1.1px solid #c9c9c9; border-radius:8px;
        padding:13px 16px; display:flex; flex-direction:column;
        align-items:center; gap:9px }
.zone .zt { font-size:11px; font-weight:700; color:#1a1a1a; letter-spacing:1px }
```

## 六、逻辑类型 → 骨架 + 连线策略

| 逻辑类型 | 首选骨架 | 连线 | 禁用写法 |
|---|---|---|---|
| 线性顺序 | 纵向主干 / 横向流水线 | `.arrow` CSS 竖线 | 折回箭头 |
| 阶段推进 | 横向时间轴 / 分层堆叠 | 阶段间横箭头 | 彩色实底段头 |
| 条件分支 | 上下分叉 / 左右对照 | `.branch` + 出口文字 | ⛔ 旋转正方形菱形 |
| 迭代收敛 | 纵向循环 / 横向循环 | `.loop-note` 虚边卡片 | ⛔ 折回箭头 |
| 并行汇总 | 竖向并行→底部汇合 | flex justify | 绝对定位连线 |
| 模块化系统 | 骨架 A（分层+侧栏） | 层间大箭头 | position:absolute |
| 核心辐射 | 骨架 B（3×3 放射） | grid 自动 | — |
| 方法对比 | 骨架 C（泳道）/ 矩阵 | 列头灰底 | 彩色表头 |
