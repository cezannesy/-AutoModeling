/// <reference types="vite/client" />

interface AModelingBridge {
  startup: { acceptDisclaimer(): Promise<{ ok: boolean }> }
  workflow: { openProjectFolder(workflowId: string): Promise<{ opened: boolean }> }
}

declare global {
  interface Window { amodeling?: AModelingBridge }
}

export {}
