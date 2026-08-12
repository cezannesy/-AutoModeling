import { create } from 'zustand'
import { api } from './api'
import type { CompetitionTemplate, Workflow } from './types'

interface AppState {
  templates: CompetitionTemplate[]
  workflows: Workflow[]
  loading: boolean
  error: string | null
  loadTemplates: () => Promise<void>
  loadWorkflows: () => Promise<void>
}

export const useAppStore = create<AppState>((set) => ({
  templates: [],
  workflows: [],
  loading: false,
  error: null,
  loadTemplates: async () => {
    set({ loading: true, error: null })
    try {
      set({ templates: await api.templates(), loading: false })
    } catch (error) {
      set({ error: error instanceof Error ? error.message : '模板加载失败', loading: false })
    }
  },
  loadWorkflows: async () => {
    set({ loading: true, error: null })
    try {
      set({ workflows: await api.workflows(), loading: false })
    } catch (error) {
      set({ error: error instanceof Error ? error.message : '工作流加载失败', loading: false })
    }
  },
}))

