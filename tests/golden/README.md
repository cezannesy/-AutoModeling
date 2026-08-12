# 黄金样例：2024 国赛 C 题“农作物的种植策略”

这里保存的只有可重复验收契约，不包含第三方题面或附件。题面由运行脚本从全国大学生数学建模竞赛官方网站下载到 `build-cache/golden/`，并按固定 SHA-256 校验。

## 前置条件

黄金样例必须调用真实、支持工具调用的 OpenAI 兼容连接。两种运行方式二选一：

1. 隔离运行：设置 `MAS_GOLDEN_BASE_URL`、`MAS_GOLDEN_API_KEY` 和 `MAS_GOLDEN_MODEL`。脚本启动独立后端和独立数据库，密钥不会写入源码、报告或控制台。
2. 复用已启动的 AModeling：设置 `MAS_GOLDEN_APP_URL`，可选设置 `MAS_GOLDEN_CONNECTION_ID`。运行器只通过公开 API 使用连接，不读取或解密数据库。所选连接必须是实际会被所有黄金步骤使用的连接。

缺少这两类前置条件时，脚本以退出码 `2` 输出 `PREREQUISITE_NOT_MET`，不会用模拟结果冒充真实全链通过。

## 运行

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/fetch-golden-input.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-golden.ps1
```

### Isolated reuse of an AModeling saved connection

The saved-connection path is explicit and reads only the selected profile from
`%APPDATA%\AModeling\db\studio.db`. It creates a new database below the
golden run directory and copies only the profile's opaque Windows DPAPI ciphertext
and its exact capability-cache entry. Workflows, workspaces, bindings, messages,
logs, and artifacts are never copied.

Run the synthetic, side-effect-free tool roundtrip before authorizing a paid full
chain:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-golden.ps1 `
  -UseSavedConnection -ProbeOnly
```

If more than one profile exists, pass `-ConnectionId <id>`. Probe-only mode wipes
the cloned ciphertext and custom headers with SQLite secure delete and `VACUUM`,
then removes the isolated backend log. It does not create a workflow or execute a
local tool. A full run uses the same isolation but deliberately retains its private
run database so failed runs and citation checkpoints remain auditable.

After reviewing the probe result, the paid strict run is:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-golden.ps1 `
  -UseSavedConnection -SkipFetch
```

可用 `-InputDirectory` 指向已经按契约准备好的 C 题目录。官方 ZIP 和提取后的文件只保存在构建缓存；`SOURCE.json` 记录来源、ZIP 哈希和逐文件哈希。

运行器创建 `comp_cumcm` 严格 PDF 工作流，开启两轮上限的论文改进。分析、建模、编程和论文等普通检查点由脚本记录后自动批准；一旦出现 `citation_verification` 检查点，运行器立即失败并保留项目供人工处理，绝不自动确认、删除或跳过引用。

成功必须同时满足：八个步骤全部完成、所有契约产物达到最小体积、`all_results.json` 为非空且仅含有限数值、论文改进至少执行一轮且不超过两轮、没有未解决 P0/P1、引用记录全部验证、引用报告未解决数为零，以及最终 PDF 和编译报告存在。

运行摘要写入 `build-cache/golden/runs/<时间>/golden-result.json`，其中不包含 API Key。
