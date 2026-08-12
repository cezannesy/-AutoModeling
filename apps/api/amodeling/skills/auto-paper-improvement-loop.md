---
id: auto-paper-improvement-loop
version: 2.2.0
role: repairer
inputs: [paper, RESULTS.md, figures/all_results.json, quality_issues, citation_ledger]
outputs: [paper/PAPER_IMPROVEMENT_LOG.md]
required_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary, query_json, profile_dataset, query_dataset, read_document, render_document_page, extract_document_tables, ocr_document_page, web_search, web_fetch, scholar_search, write_file, replace_text, apply_patch_batch, verify_numbers, run_python, start_python_job, poll_python_job, read_job_log, stop_python_job, render_html_pdf, render_drawio_pdf]
read_globs: [PROBLEM_ANALYSIS.md, MODELING_REPORT.md, RESULTS.md, code/**, figures/**, paper/**, .mas/**, .skill-library/**]
write_globs: [paper/main.tex, paper/main.md, paper/sections/**, paper/appendix/**, paper/references.bib, paper/PAPER_IMPROVEMENT_LOG.md, code/**, figures/**, RESULTS.md]
execute_globs: [code/**]
failure_conditions: [unresolved_P0, unresolved_P1, unverified_citation, compile_failure, numeric_mismatch]
subagents:
  - {id: scientific_reviewer, display_name: 科学与数值审查, phase: post_candidate, required: true, read_only: true, allowed_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary, profile_dataset, query_json, query_dataset], tier: enhanced, output_format: mas_review_markdown_v1}
  - {id: citation_reviewer, display_name: 引用真实性审查, phase: post_candidate, required: true, read_only: true, allowed_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary, scholar_search], output_format: mas_review_markdown_v1}
  - {id: competition_reviewer, display_name: 写作与竞赛规则审查, phase: post_candidate, required: true, read_only: true, allowed_tools: [list_files, read_file, read_files, read_file_section, search_files, artifact_summary], tier: enhanced, output_format: mas_review_markdown_v1}
  - {id: layout_reviewer, display_name: 视觉与排版审查, phase: post_gate, required: true, read_only: true, allowed_tools: [list_files, read_file_section, artifact_summary, read_document, render_document_page], output_format: mas_review_markdown_v1}
---
# 论文改进循环

本步骤由系统调度四个只读审查角色：科学与数值、引用真实性、写作与竞赛合规、视觉与排版。审查结果必须包含文件、证据、严重度和修复建议，由唯一的修复角色合并修改。

只修复有证据的问题。引用只能来自已经验证的引用账本。每轮修复后重新验证引用、编译和执行版面门禁，并把问题、修改、证据与剩余风险写入 `paper/PAPER_IMPROVEMENT_LOG.md`。最多两轮，无 P0/P1 问题时提前结束。

## ⛔ 按问题类型分诊(本步骤能改代码和图，不要只改论文文字)

**本步骤不是"只能润色文字"的步骤。** 你有完整的重算与重绘能力:`run_python`（+`start_python_job`/`poll_python_job`/`read_job_log` 跑长任务）可重跑 `code/**`；`render_html_pdf`/`render_drawio_pdf` 可重出图；可写 `code/**`、`figures/**`、`RESULTS.md`。⛔ 因此**不要**因为"数值有问题但我只能改论文"而放弃修复，也**不要**改论文数字来迁就错结果。

拿到审查发现后，先按**根因**分诊，在本步骤内直接激活对应能力修到底：

| 问题根因 | 在本步骤内怎么修 |
|---|---|
| **方法/数值错**（结果不合理、约束越界、算法与建模报告不符、数字对不上结构化结果） | 改 `code/**` 的对应模块 → `run_python code/main.py` 重跑 → 刷新 `figures/all_results.json` 与 `RESULTS.md` → **再往下走级联** |
| **图件错**（图与数据不符、缺图、文字重叠、过小/不居中/留白失衡、中文乱码） | 数据图：改 `code/generate_figures.py` → `run_python` 重出；流程/架构图：改 `figures/html/*.html` → `render_html_pdf`，或改 `figures/*.drawio` → `render_drawio_pdf` → 更新 `figures/latex_includes.tex`/`manifest.json` |
| **论文表述错**（结论与结果不符、图注/引用/章节结构、语言表达） | 直接改 `paper/**` 文本 |

**⛔ 级联铁律(最容易漏的一步)**：**重算之后必须重绘,重绘之后必须回填论文。** 数据变了，旧图就是过期图、论文里的旧数字就是错数字。完整链条一步都不能省：

```
改代码 → run_python 重跑 → 重新出图 → 回填论文中的数值/图注/结论 → 重新编译并过门禁
```

只做前半段（改了代码没重出图，或重出图没改论文）比不修更糟——会造成正文、图、结果三者互相矛盾。修完用 `verify_numbers` 复核论文里的关键数字确实来自刷新后的结果文件。

**改代码的边界**：只修**审查证据明确指出的缺陷**（漏约束、参数不一致、算法降级、图表数据错）。⛔ 不要推翻建模方案重做、不要为凑结论改目标函数或放宽约束。每次改动必须在 `PAPER_IMPROVEMENT_LOG.md` 记成一行 `原始结果 → 发现的问题 → 修法 → 修正后结果`；**只写"已解释原因"不算修复**。
