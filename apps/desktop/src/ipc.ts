import { BrowserWindow, ipcMain, shell } from 'electron'
import { existsSync } from 'node:fs'
import { relative, resolve } from 'node:path'

interface DesktopIpcOptions {
  getWindow: () => BrowserWindow | null
  getApiPort: () => number
  workspaceRoot: string
}

function workflowId(value: unknown): string {
  if (typeof value !== 'string' || !/^[a-zA-Z0-9_-]{6,80}$/.test(value)) throw new Error('工作流 ID 无效')
  return value
}

export function registerDesktopIpc(options: DesktopIpcOptions) {
  ipcMain.handle('startup:accept-disclaimer', () => ({ ok: true }))
  ipcMain.handle('workflow:open-project-folder', async (_event, rawWorkflowId: unknown) => {
    const id = workflowId(rawWorkflowId)
    const response = await fetch(`http://127.0.0.1:${options.getApiPort()}/api/workflows/${encodeURIComponent(id)}`, { signal: AbortSignal.timeout(5000) })
    if (!response.ok) throw new Error(`无法读取工作流目录（HTTP ${response.status}）`)
    const payload = await response.json() as { workspace_dir?: unknown }
    if (typeof payload.workspace_dir !== 'string') throw new Error('工作流目录无效')
    const root = resolve(options.workspaceRoot)
    const candidate = resolve(payload.workspace_dir)
    const child = relative(root, candidate)
    if (!child || child.startsWith('..') || child.includes(':') || !existsSync(candidate)) throw new Error('工作流目录不在受控工作区内')
    const result = await shell.openPath(candidate)
    if (result) throw new Error(`无法打开项目文件夹：${result}`)
    return { opened: true }
  })
}
