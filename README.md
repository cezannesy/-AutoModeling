# AModeling

> 面向数学建模竞赛的本地桌面工作流工具。使用用户自行配置的模型 API，完成从赛题分析、建模、编程、图表、流程图到论文与编译检查的可恢复工作流。

AModeling 是一个 Windows 桌面应用，基于 Electron、React、FastAPI、SQLite、MAS Skills 与受控 MCP 工具构建。它只运行本地客户端逻辑：项目、工作流状态、连接配置与密钥均保存在当前 Windows 用户环境中；模型请求仅通过用户配置的 API 连接发出。

本仓库以 [PolyForm Noncommercial License 1.0.0](LICENSE) 发布，允许非商业使用、学习、研究、修改与分发；商业使用需要另行取得许可。

## 目录

- [功能概览](#功能概览)
- [系统架构](#系统架构)
- [工作流与产物](#工作流与产物)
- [运行要求](#运行要求)
- [安装与识别本机依赖](#安装与识别本机依赖)
- [快速开始](#快速开始)
- [配置模型连接](#配置模型连接)
- [项目结构](#项目结构)
- [本地数据与隐私](#本地数据与隐私)
- [开发、测试与打包](#开发测试与打包)
- [常见问题](#常见问题)
- [贡献与许可证](#贡献与许可证)

## 功能概览

- 内置 22 个数学建模竞赛模板及 PDF/DOCX 工作流分支。
- 覆盖赛题分析、建模求解、编程实现、数据图表、流程/架构图、论文写作和编译合规检查。
- 支持 OpenAI/Codex 与 Anthropic/Claude 两个模型组，并通过本地连接配置保存端点、模型和密钥。
- 支持 OpenAI 兼容 `Chat Completions`、`Responses` 等端点；正式工作流要求连接通过真实工具调用往返探测。
- 使用 MAS Skills 约束各步骤的输入、产物、工具权限与质量要求；根 Agent 写入正式产物，审查 Agent 提供只读意见。
- 支持安全暂停、断电/崩溃恢复、人工检查点、工作流日志、产物浏览、项目导出和内置编辑器。
- 支持结构化结果、图表清单、LaTeX 预处理、引用检查、DOCX 格式检查和论文 PDF 质量检查。

本项目**不包含**账号系统、登录、积分、支付、托管 API、供应商代理、远程更新服务或任何应用自有 API Key。

## 系统架构

```mermaid
flowchart LR
  UI[Electron + React] --> IPC[受限 IPC]
  IPC --> API[FastAPI 本地服务]
  API --> DB[(SQLite)]
  API --> Engine[Workflow State Machine]
  Engine --> Host[Node Agent Host]
  Host --> Codex[Codex SDK]
  Host --> Claude[Claude Agent SDK]
  Engine --> MCP[受控 MCP 工具]
  MCP --> Workspace[本地项目工作区]
  Engine --> Gate[确定性质量门禁]
  Gate --> Workspace
  Codex --> UserAPI[用户配置的 API]
  Claude --> UserAPI
```

### 组件职责

| 组件 | 位置 | 职责 |
| --- | --- | --- |
| 桌面主进程 | `apps/desktop` | 启动 Electron、本地 FastAPI、动态端口、DPAPI 密钥保护和受限 IPC。 |
| Web 界面 | `apps/web` | 工作流、设置、日志、产物和编辑器界面。 |
| 本地后端 | `apps/api/amodeling` | 模板解析、工作流状态机、SQLite、质量门禁、产物和工具服务。 |
| Agent Host | `apps/agent-host` | Codex SDK、Claude Agent SDK 的统一适配与事件转发。 |
| MAS Skills | `apps/api/amodeling/skills` | 每一步的角色、输入输出、工具权限、失败条件和产物契约。 |
| 模板与资源 | `resources/templates` | 竞赛模板、文档类和已审计的非字体格式资产。 |

## 工作流与产物

标准竞赛 PDF 主链通常包括：

```text
赛题分析
  -> 建模求解
  -> 编程实现
  -> 数据图表
  -> 流程/架构图
  -> 竞赛论文撰写
  -> 编译与合规检查
  -> 可选论文改进
```

实际步骤会由模板参数决定，例如输出类型、语言、检查点和论文改进开关。每一步按以下方式推进：

1. 解析模板、阶段输入和 Skill 权限。
2. 根 Agent 在阶段允许的工作区范围内产生候选产物。
3. 执行路径、文件格式、单次权威运行、数值、图表、论文和编译等确定性检查。
4. 在需要的阶段运行只读审查 Agent，并由根 Agent 增量修复有证据的问题。
5. 通过检查后进入人工检查点或原子提交正式产物。

### 常见正式产物

```text
PROBLEM_ANALYSIS.md
MODELING_REPORT.md
code/main.py
RESULTS.md
figures/all_results.json
figures/manifest.json
paper/main.tex | paper/main.md
paper/main.pdf | paper/main.docx
paper/COMPILE_REPORT.md
```

编程阶段的 `figures/all_results.json` 是后续图表、表格和论文引用的结构化结果来源。工作流会保留不可变产物版本与运行记录，以便暂停后续接、定位失败和追踪下游失效。

## 运行要求

当前目标平台为 **Windows 11 x64**。本仓库不分发大体积 Runtime；请在目标机器自行安装下列依赖。

| 类别 | 最低要求 | 用途 |
| --- | --- | --- |
| Node.js | 22+ | Electron、前端与 Agent Host。 |
| pnpm | 10+ | JavaScript 依赖与脚本管理。 |
| Python | 3.11+ | FastAPI、工作流工具、建模与绘图。 |
| Python 包 | `requirements-workflow.txt` | 数据处理、优化、绘图、文档分析等。 |
| TeX 发行版 | XeLaTeX 或 PDFLaTeX | PDF 论文编译。 |
| Pandoc | 可选，DOCX 工作流需要 | Markdown/DOCX 转换。 |
| Ghostscript | 可选，PDF 检查需要 | PDF 渲染与检查。 |
| Draw.io | 可选，图形工作流需要 | 可编辑流程/架构图导出。 |
| `pdftotext` / Tesseract | 可选 | PDF 文本提取和 OCR 回退。 |

建议将系统工具加入 `PATH`。若工具缺失，仅依赖该工具的工作流步骤会提示相应配置问题；不使用该分支的普通项目仍可启动和编辑。

## 安装与识别本机依赖

打开应用的“设置 -> 本机依赖”可查看后端实际发现的程序。这个页面只读取当前 Python 环境与当前进程的 `PATH`，**不会**安装、下载或修改系统软件。安装新工具或修改 `PATH` 后，应完全退出 AModeling 后重新打开，再点击页面右上角的刷新按钮确认状态。

### 依赖优先级

| 工具 | 是否必需 | 何时使用 | 安装或配置要点 |
| --- | --- | --- | --- |
| Python 3.11+ | 必需 | 后端、建模、绘图、文档工具。 | 安装 Python 3.11 或更高版本；开发环境建议用项目 `.venv`。可用 `MAS_PYTHON` 指向指定的 `python.exe`。 |
| PowerShell、Command Prompt | Windows 自带 | Agent 运行系统命令。 | 中文 Windows 11 默认已提供，无需额外安装。 |
| Bash | 可选 | 使用 Bash 命令或兼容脚本的步骤。 | 推荐安装 Git for Windows，并将其 `bin` 目录加入 `PATH`，使 `bash.exe` 可被发现。 |
| XeLaTeX / PDFLaTeX | PDF 工作流必需 | 编译 LaTeX 论文。 | 安装 MiKTeX 或 TeX Live，并确保 `xelatex.exe` 或 `pdflatex.exe` 所在目录在 `PATH`。 |
| Pandoc | DOCX 工作流必需 | Markdown 与 DOCX 转换。 | 安装 Pandoc，并将 `pandoc.exe` 所在目录加入 `PATH`。 |
| Ghostscript | 推荐 | PDF 渲染、页面与图像检查。 | 安装 64 位 Ghostscript，并将包含 `gswin64c.exe` 的目录加入 `PATH`。 |
| Draw.io Desktop | 推荐 | 导出带可编辑源的流程图、架构图。 | 安装 Draw.io Desktop；可将程序目录加入 `PATH`，或设置 `MAS_DRAWIO_EXE` 为完整可执行文件路径。 |
| Poppler `pdftotext` | 推荐 | 从文本型 PDF 提取题面文字。 | 安装 Poppler for Windows，并将其中的 `Library\\bin` 或 `bin` 目录加入 `PATH`。 |
| Tesseract OCR | 扫描型 PDF 推荐 | 对扫描页或图片中的文字执行 OCR。 | 安装 Tesseract OCR，并将包含 `tesseract.exe` 的目录加入 `PATH`；中文题面还应安装简体中文语言数据。 |

### 安装 Python 包

应用发现 Python 后，还需要在**同一个 Python 解释器**中安装工作流依赖。开发环境执行：

```powershell
py -3.11 -m pip install -r apps\api\requirements-workflow.txt
```

便携版或打包版在其安装目录下执行同样的命令，只需将 requirements 路径替换为实际位置，例如：

```powershell
py -3.11 -m pip install -r "C:\path\to\AModeling\resources\api\requirements-workflow.txt"
```

若使用虚拟环境，先激活虚拟环境，或明确指定解释器：

```powershell
$env:MAS_PYTHON = 'D:\PythonEnvs\amodeling\Scripts\python.exe'
& $env:MAS_PYTHON -m pip install -r 'C:\path\to\AModeling\resources\api\requirements-workflow.txt'
```

`MAS_PYTHON` 是唯一的 Python 路径覆盖项。设置后应从同一个 PowerShell 窗口启动应用，或将其写入 Windows 用户环境变量后重新登录/重新启动应用。

### 将工具加入 PATH

推荐使用 Windows 图形界面，以免覆盖已有 `PATH`：

1. 在开始菜单搜索“编辑账户的环境变量”，打开“环境变量”。
2. 在“用户变量”中选择 `Path`，点击“编辑”。
3. 点击“新建”，添加工具所在的**目录**，而不是可执行文件本身。
4. 保存全部窗口，完全退出并重新启动 AModeling。

常见目录示例：

```text
C:\Program Files\Git\bin
C:\Program Files\MiKTeX\miktex\bin\x64
C:\Program Files\Pandoc
C:\Program Files\gs\gs10.xx.x\bin
C:\Program Files\draw.io
C:\tools\poppler\Library\bin
C:\Program Files\Tesseract-OCR
```

安装目录会随版本变化，以实际安装路径为准。仅 Draw.io 支持单独的完整路径覆盖：

```powershell
$env:MAS_DRAWIO_EXE = 'C:\Program Files\draw.io\draw.io.exe'
```

### 在启动前验证

在新开的 PowerShell 中执行下列命令；返回完整路径表示该程序已经可以被 AModeling 发现：

```powershell
py -3.11 --version
where.exe xelatex
where.exe pdflatex
where.exe pandoc
where.exe gswin64c
where.exe draw.io
where.exe pdftotext
where.exe tesseract
where.exe bash
```

缺少某项时，只需补装该工具或修正对应目录的 `PATH`，不必重装 AModeling。便携版已包含 Electron 与 Agent Host，正常使用便携版不要求另行安装 Node.js 或 pnpm；这两个工具仅用于从源码开发、测试和重新打包。

## 快速开始

### 1. 克隆并安装 JavaScript 依赖

```powershell
git clone <your-fork-or-repository-url> amodeling
Set-Location amodeling

corepack enable
pnpm install
```

### 2. 创建 Python 环境并安装工作流依赖

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -r apps\api\requirements-workflow.txt
```

如 Python 不在默认位置，设置 `MAS_PYTHON`：

```powershell
$env:MAS_PYTHON = 'C:\path\to\python.exe'
```

### 3. 启动开发环境

```powershell
pnpm dev
```

该命令会同时启动：

- FastAPI：`127.0.0.1:17831`
- Vite 开发服务器：`127.0.0.1:5173`
- Electron 桌面窗口

首次启动后，在“设置”中创建自己的模型连接，再创建项目并上传题面或附件。

## 配置模型连接

应用不会提供默认模型服务。每台设备都需要在设置页中添加自己的连接配置。

### OpenAI/Codex 组

- 填写 OpenAI 兼容服务的 Base URL、API Key 和模型 ID。
- Base URL 可使用根地址、`/v1`、`/chat/completions` 或 `/responses` 形式，应用会进行规范化。
- OpenAI 组默认上下文窗口为 270K Token，若连接探测识别到更低限制会按实际限制收缩。

### Anthropic/Claude 组

- 填写支持 Claude Agent SDK 的服务端点、API Key 和模型 ID。
- Claude 组默认上下文窗口为 1M Token，实际限制以用户配置或探测结果为准。

### 连接探测

正式工作流必须使用支持工具调用的连接。连接测试会验证文本响应、工具调用往返、流式能力和必要的使用量信息；仅支持纯文本的中转站不能绑定正式工作流。

API Key 使用 Windows DPAPI 加密保存于本机。密钥不会写入项目导出、SQLite 工作流记录、日志或前端页面。

## 本地数据与隐私

默认应用数据目录：

```text
%APPDATA%\AModeling
```

可在启动前自定义：

```powershell
$env:MAS_DATA_DIR = 'D:\AModelingData'
pnpm dev
```

该目录通常包含：

```text
AModeling/
  app.db                 # 本地 SQLite 状态与连接元数据
  workspaces/            # 用户项目及正式产物
  sdk-sessions/          # SDK 会话与恢复事件
  tex-extensions/        # 用户确认后安装的本地 TeX 扩展
  logs/                  # 本地应用日志
```

请将该目录视为个人工作数据，定期备份。模型请求会发送执行当前任务所需的题面、数据片段、代码或论文内容至**你选择的 API 服务商**；发送范围取决于模型、Skill 和工具调用。

## 项目结构

```text
.
├─ apps/
│  ├─ agent-host/        # Codex / Claude SDK 适配器
│  ├─ api/               # FastAPI 后端、工作流、Skills、测试
│  ├─ desktop/           # Electron 主进程、preload 与打包配置
│  └─ web/               # React + Vite 用户界面
├─ resources/
│  └─ templates/         # 竞赛模板与格式资源
├─ scripts/              # 开发、测试、目录清理和密钥扫描脚本
├─ docs/                 # 设计、兼容性与实现文档
├─ tests/                # 端到端或共享测试资产
├─ THIRD_PARTY_NOTICES.md
└─ package.json
```

`supabase/` 若存在，仅保留为独立的历史/服务端资料；本地桌面应用不读取、启动或调用其中的代码与配置。

## 开发、测试与打包

### 常用命令

| 命令 | 说明 |
| --- | --- |
| `pnpm dev` | 同时启动后端、前端和 Electron。 |
| `pnpm build` | 构建 Skills、Agent Host、前端和桌面主进程。 |
| `pnpm test` | 运行 Agent Host、API 和前端测试。 |
| `pnpm test:e2e` | 运行 Playwright 测试。 |
| `pnpm package` | 构建不含 Runtime 的 Windows Electron 安装包。 |
| `powershell -File scripts/scan-release-secrets.ps1` | 扫描常见密钥、会话和云端配置泄漏。 |

### 本地后端单独启动

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev-api.ps1
```

### 发布前检查

```powershell
pnpm build
pnpm test
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\scan-release-secrets.ps1
git diff --check
```

`pnpm package` 仅封装 Electron、前端、后端、Agent Host、Skills 与模板资源；它不会打包 Python、TeX、字体、Pandoc、Ghostscript 或 Draw.io。安装后的目标机器仍须满足[运行要求](#运行要求)。

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `MAS_PYTHON` | 指定启动后端和执行工作流的 `python.exe` 绝对路径。 |
| `MAS_DATA_DIR` | 覆盖默认本地数据目录。 |
| `MAS_TEMPLATE_DIR` | 开发或测试时覆盖模板资源目录。 |
| `MAS_ELECTRON_EXE` | 开发/诊断时指定 Electron 可执行文件。 |
| `MAS_DRAWIO_EXE` | 指定 Draw.io 可执行文件。 |

请勿将 API Key、`.env`、SQLite 数据库、用户项目、构建产物或会话文件提交到 Git。

## 常见问题

### 找不到 Python

确认 `py -3.11` 或 `python.exe` 可用；否则设置 `MAS_PYTHON` 为 Python 3.11+ 的绝对路径。

### 连接测试失败

检查 Base URL、模型 ID、API Key 和中转站是否支持工具调用。HTTP 401 通常表示凭据错误；400/422 通常表示端点或协议不兼容；502/503/504 通常来自上游或网关暂时不可用。

### LaTeX 编译失败或缺少宏包

安装 XeLaTeX/PDFLaTeX 与模板需要的 TeX 宏包。应用不会自动安装系统级软件。若工作流明确请求安装扩展，请仅安装到应用管理的本地扩展目录，并保留来源与版本记录。

### PDF 中题面文字乱码或图片无法识别

优先上传题目附带的原始文本、表格或数据文件；对于扫描 PDF，请安装 Tesseract 并确认语言包可用。必要时可在项目中补充提取后的文本作为用户数据。

### 打包后无法运行

便携版已经包含 Electron，不需要安装 Node.js 或 pnpm。请确认目标机器具备 Python 3.11+ 与后端 Python 包；涉及论文与图形的项目还需要相应系统工具。查看“设置 -> 本机依赖”或 `%APPDATA%\AModeling\logs` 获取本地诊断信息。

## 安全边界

- Electron renderer 不直接访问 Node、SQLite 或 API Key。
- 本地 IPC 只暴露白名单操作，并验证调用参数。
- API Key 使用 Windows DPAPI 本地加密；没有托管密钥或远程账户。
- 受控 MCP 工具按工作流阶段、Skill 和路径权限执行文件、代码与网络操作。
- 用户代码、下载内容和外部网页数据不应被视为可信输入；请审阅生成代码、结果和论文后再使用。

## 贡献与许可证

欢迎提交 issue、修复、测试夹具和文档改进。提交前请运行构建、相关测试、密钥扫描和 `git diff --check`。贡献内容将按本仓库的 [PolyForm Noncommercial License 1.0.0](LICENSE) 发布。

第三方组件、模板资产和许可证说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。新增 Skills、模板、脚本和资源必须具有可再分发的许可证与来源记录。
