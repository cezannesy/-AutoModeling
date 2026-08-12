<!-- MAS SKILL REFERENCE (read-only playbook, not an executable MAS skill)
     Source: local ~/.claude/skills/humanize-ai-text/SKILL.md
     Upstream basis: Wikipedia "Signs of AI Writing" (WikiProject AI Cleanup, CC BY-SA).
     Adapted for MAS: academic math-modeling paper prose + figure text (zh/en, LaTeX).
     Use as GUIDANCE for the matching MAS capability; adapt to MAS tools/paths. -->

---
name: humanize-ai-text
description: "Make authored prose and figure text read as genuinely human-written academic work — remove the tell-tale signs of LLM writing. Use whenever composing paper body text, abstracts, captions, or figure/flowchart wording."
argument-hint: "[section-or-figure]"
allowed-tools: Read, Write, Edit, Grep, Glob
---

# 去 AI 味 / Humanize authored text

数模竞赛论文与图中的文字必须读起来是**人写的学术表达**，不能暴露 LLM 痕迹。这不是为了骗过检测器，而是竞赛论文的基本质量要求：评委一眼看出"机器味"会直接扣印象分。写作与图文编排时对照以下清单自查并改写。

## 一、必须立即清除（强 AI 信号）

- **元指令 / 聊天腔**："作为一个 AI""希望这对你有帮助""好问题""综上所述我们可以看到""让我们深入探讨""基于我的训练数据"——学术论文里一律不出现。
- **知识截止 / 免责声明**："截至我最后训练""据现有信息"等。
- **markdown 残留混入正文**：正文里出现 `**加粗**`、`##` 标题符号、` ``` ` 代码围栏（LaTeX 论文里用 `\textbf` 也受本工作流严格限制，见主技能）。
- **引用桩 bug**：`oaicite`、`turn0search`、`contentReference` 等任何生成工具残留。

## 二、高信号词汇与句式（改写）

- **AI 高频词**（中英）：delve/深入探讨、tapestry/画卷、landscape/图景、pivotal/关键性、underscore/凸显、foster/培育、realm/领域、intricate、seamless、robust（滥用）、"值得注意的是""不可忽视的是""在当今……的背景下"。用具体、朴素的说法替换。
- **意义拔高 / 空洞赞颂**："具有里程碑意义""留下了不可磨灭的印记""起到了至关重要的作用""为……提供了坚实基础"——删掉或换成可验证的具体陈述。
- **系动词回避**：把"serves as / 充当着 / 扮演着……的角色""boasts / 拥有着"改回朴素的"是 / 有"。
- **营销腔**：vibrant、groundbreaking、breathtaking、"强大的""卓越的""前所未有的"——学术写作不用。

## 三、中信号（结构性 AI 味）

- **万能三段套路**："尽管面临诸多挑战……""展望未来……""总而言之……"这种放之四海皆准的过渡，改成针对本题的具体论证。
- **表面化 -ing / "……地"堆叠**："highlighting the importance of""fostering……""从而实现了……进而推动了……"——合并为直接陈述。
- **填充短语**："in order to→to""due to the fact that→because""为了能够→为""此外，/值得一提的是，"开头滥用——精简。
- **模糊归因**："专家认为""相关研究表明""业界普遍认为"——学术论文要给出具体来源或删除。
- **强行三元组 / 排比**："创新、启发与洞见""不仅……而且……""这不只是……更是……"——真实写作不会每处都凑三个。

## 四、风格信号

- **破折号滥用**：不要用大量 `—` 制造强调节奏；中文用正常标点。
- **图表做主语**：段落以"图 X 展示了……""Figure X shows……"开头是明显 AI 痕迹。**图表应作旁证融入论证**："候选方案的造价随规模上升（图~\ref{}）"，而不是让图当句子主语。
- **完美对称**：每段等长、每节都恰好三点、每问结构机械重复——人写的会有自然的长短起伏与侧重。

## 五、数模论文专属

- **禁止暴露流程**：正文/图文中不得出现"AI 生成""子智能体""工作流""自动完成""本模型（指 LLM）""agent"等；也不得泄露内部文件名（RESULTS.md、all_results.json、PROBLEM_ANALYSIS 等）与路径。
- **正文引用图表只用** `图~\ref{}`/`表~\ref{}`，题注只写中文标题本身（不带编号/来源/可编辑源括注）。
- 语气面向评委：陈述模型、方法、数据、结论本身，克制、准确、有依据；不空喊口号，不写强结论（除非有严格证明）。

## 工作流

1. 写完一节/一图文字后，对照上面五类逐条扫读。
2. 命中即改写：能删则删（填充、拔高、免责），能换则换（AI 高频词→朴素词、系动词回避→是/有），结构套路→针对本题的具体论证。
3. 图表衔接改为旁证式，避免图表做主语。
4. 终检：整段读一遍，问自己"这像不像一个人类作者为这道题写的"，不像就重写。

（本机对应工具：`~/.claude/skills/humanize-ai-text/scripts/detect.py|transform.py` 可机检英文文本；MAS 环境下以人工对照本清单改写为主。）
