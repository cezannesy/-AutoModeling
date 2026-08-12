import { app, BrowserWindow, dialog, shell } from 'electron'
import { ChildProcessWithoutNullStreams, spawn, spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { createServer } from 'node:net'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import log from 'electron-log/main.js'
import { registerDesktopIpc } from './ipc.js'

const __dirname = dirname(fileURLToPath(import.meta.url))
const isDevelopment = process.env.NODE_ENV === 'development'
let apiPort = 17831
let backend: ChildProcessWithoutNullStreams | null = null
let mainWindow: BrowserWindow | null = null
let quitting = false
let backendStartupFailure: Error | null = null

const BACKEND_MODULES = [
  'fastapi', 'uvicorn', 'websockets', 'pydantic', 'multipart', 'httpx',
  'PyPDF2', 'fitz', 'docx', 'cryptography', 'bs4', 'duckdb', 'pylatexenc',
  'tiktoken', 'PIL', 'numpy', 'pandas', 'scipy', 'matplotlib', 'seaborn',
  'sklearn', 'statsmodels', 'openpyxl', 'networkx', 'sympy', 'pulp',
]

const captureFlagIndex = process.argv.indexOf('--mas-capture')
if (captureFlagIndex !== -1) {
  const configPath = process.argv[captureFlagIndex + 1]
  if (!configPath) app.exit(3)
  else {
    void import('./capture.js').then(({ runCaptureMode }) => runCaptureMode(configPath)).catch(() => app.exit(3))
  }
}

const singleInstance = captureFlagIndex !== -1 ? true : app.requestSingleInstanceLock()
for (const stream of [process.stdout, process.stderr]) {
  stream?.on('error', (error: NodeJS.ErrnoException) => {
    if (error.code !== 'EPIPE') throw error
  })
}
if (!singleInstance) app.quit()
else app.on('second-instance', () => {
  if (!mainWindow) return
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  mainWindow.focus()
})

function resourcePath(...parts: string[]) {
  return isDevelopment ? join(__dirname, '..', '..', '..', ...parts) : join(process.resourcesPath, ...parts)
}

function commandOutput(command: string, args: string[]): string | null {
  const result = spawnSync(command, args, { encoding: 'utf8', windowsHide: true })
  if (result.status !== 0) return null
  const value = String(result.stdout || '').trim().split(/\r?\n/)[0]
  return value && existsSync(value) ? value : null
}

function resolvePython(): string {
  const explicit = process.env.MAS_PYTHON?.trim()
  if (explicit && existsSync(explicit)) return explicit
  const launcherPython = commandOutput('py.exe', ['-3.11', '-c', 'import sys; print(sys.executable)'])
  if (launcherPython) return launcherPython
  const anyPython3 = commandOutput('py.exe', ['-3', '-c', 'import sys; print(sys.executable)'])
  if (anyPython3) return anyPython3
  const python = commandOutput('python.exe', ['-c', 'import sys; print(sys.executable)'])
  if (python) return python
  throw new Error('未找到 Python 3.11+。请安装 Python 3.11 或设置 MAS_PYTHON 为 python.exe 的绝对路径。')
}

function verifyPythonDependencies(python: string, apiDir: string) {
  const probe = [
    'import importlib.util, json, sys',
    `modules = ${JSON.stringify(BACKEND_MODULES)}`,
    'missing = [name for name in modules if importlib.util.find_spec(name) is None]',
    'print(json.dumps({"major": sys.version_info.major, "minor": sys.version_info.minor, "missing": missing}))',
  ].join('; ')
  const result = spawnSync(python, ['-c', probe], { encoding: 'utf8', windowsHide: true })
  if (result.error || result.status !== 0) {
    throw new Error(`Unable to inspect Python runtime: ${result.error?.message || String(result.stderr || '').trim()}`)
  }
  let status: { major: number; minor: number; missing: string[] }
  try {
    status = JSON.parse(String(result.stdout || '').trim()) as { major: number; minor: number; missing: string[] }
  } catch {
    throw new Error(`Unable to inspect Python runtime: ${String(result.stdout || '').trim()}`)
  }
  if (status.major !== 3 || status.minor < 11) {
    throw new Error(`Python ${status.major}.${status.minor} is unsupported; Python 3.11+ is required.`)
  }
  if (status.missing.length) {
    const requirements = join(apiDir, 'requirements-workflow.txt')
    throw new Error(
      `Python is missing backend packages: ${status.missing.join(', ')}. ` +
      `Run: "${python}" -m pip install -r "${requirements}"`,
    )
  }
}

function startBackend(port: number) {
  if (isDevelopment) return
  const apiDir = resourcePath('api')
  const python = resolvePython()
  verifyPythonDependencies(python, apiDir)
  backendStartupFailure = null
  const stderr: string[] = []
  backend = spawn(python, ['-m', 'uvicorn', 'amodeling.main:app', '--host', '127.0.0.1', '--port', String(port), '--app-dir', apiDir], {
    cwd: apiDir,
    windowsHide: true,
    env: {
      ...process.env,
      PYTHONUTF8: '1',
      PYTHONDONTWRITEBYTECODE: '1',
      MAS_PYTHON: python,
      MAS_TEMPLATE_DIR: resourcePath('templates'),
      MAS_AGENT_HOST_ENTRY: resourcePath('agent-host', 'dist', 'index.js'),
      MAS_NODE_BINARY: process.execPath,
      MAS_ELECTRON_EXE: process.execPath,
      MAS_PARENT_PID: String(process.pid),
      MAS_API_PORT: String(port),
      MAS_DATA_DIR: join(app.getPath('appData'), 'AModeling'),
    },
  })
  backend.stdout.on('data', (data) => log.info(String(data).trim()))
  backend.stderr.on('data', (data) => {
    const message = String(data).trim()
    if (message) stderr.push(message)
    if (stderr.length > 20) stderr.shift()
    log.error(message)
  })
  backend.on('error', (error) => {
    backendStartupFailure = error
    log.error('Backend process error', error)
  })
  backend.on('exit', (code) => {
    if (!quitting) {
      backendStartupFailure = new Error(`Local backend exited with code ${code}. ${stderr.join('\n')}`.trim())
      log.warn(backendStartupFailure.message)
    }
    backend = null
  })
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer()
    server.unref()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      if (!address || typeof address === 'string') return server.close(() => reject(new Error('无法分配本地服务端口')))
      server.close((error) => error ? reject(error) : resolve(address.port))
    })
  })
}

function waitForHealth(port: number, timeout = 60_000): Promise<void> {
  const started = Date.now()
  return new Promise((resolve, reject) => {
    const attempt = async () => {
      try {
        const response = await fetch(`http://127.0.0.1:${port}/api/health`, { signal: AbortSignal.timeout(1500) })
        if (response.ok && (await response.json() as { ok?: boolean }).ok) return resolve()
      } catch { /* backend is still importing */ }
      if (backendStartupFailure) return reject(backendStartupFailure)
      if (Date.now() - started > timeout) reject(new Error(`本地服务健康检查超时（端口 ${port}）`))
      else setTimeout(attempt, 250)
    }
    void attempt()
  })
}

async function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1500, height: 950, minWidth: 1060, minHeight: 720,
    backgroundColor: '#e8ece9', title: 'AModeling', icon: resourcePath('icon.ico'),
    webPreferences: { preload: join(__dirname, 'preload.cjs'), contextIsolation: true, nodeIntegration: false, sandbox: true },
  })
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/.test(url)) void shell.openExternal(url)
    return { action: 'deny' }
  })
  try {
    if (isDevelopment) await mainWindow.loadURL('http://127.0.0.1:5173')
    else { await waitForHealth(apiPort); await mainWindow.loadURL(`http://127.0.0.1:${apiPort}`) }
  } catch (error) {
    log.error(error)
    await dialog.showMessageBox({ type: 'error', title: '启动失败', message: '本地服务无法启动', detail: error instanceof Error ? error.message : String(error) })
    app.quit()
  }
}

if (singleInstance && captureFlagIndex === -1) app.whenReady().then(async () => {
  if (!isDevelopment) log.transports.console.level = false
  log.transports.file.level = 'info'
  log.initialize()
  apiPort = isDevelopment ? 17831 : await freePort()
  process.env.MAS_API_PORT = String(apiPort)
  registerDesktopIpc({
    getWindow: () => mainWindow,
    getApiPort: () => apiPort,
    workspaceRoot: join(app.getPath('appData'), 'AModeling', 'workspaces'),
  })
  log.info(`Starting local backend on 127.0.0.1:${apiPort}`)
  startBackend(apiPort)
  await createWindow()
  app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) void createWindow() })
})

app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit() })
app.on('before-quit', () => {
  quitting = true
  if (backend && !backend.killed) {
    const pid = backend.pid
    if (process.platform === 'win32' && pid) spawnSync('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
    else backend.kill('SIGTERM')
    backend = null
  }
})
