import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('modelingAgent', { platform: process.platform, version: process.versions.electron })
contextBridge.exposeInMainWorld('amodeling', {
  startup: { acceptDisclaimer: () => ipcRenderer.invoke('startup:accept-disclaimer') },
  workflow: { openProjectFolder: (workflowId: string) => ipcRenderer.invoke('workflow:open-project-folder', workflowId) },
})
