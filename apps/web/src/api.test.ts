import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'

afterEach(() => vi.restoreAllMocks())

describe('API client', () => {
  it('loads all template rows', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ templates: [{ id: 'comp_cumcm' }] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    const templates = await api.templates()
    expect(templates[0].id).toBe('comp_cumcm')
  })

  it('surfaces API detail messages', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'API 认证失败' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    await expect(api.connections()).rejects.toThrow('API 认证失败')
  })

  it('sends log ordering and cursor parameters', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ logs: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    await api.logs('workflow id', { limit: 300, order: 'desc', beforeId: 42, afterId: 7 })

    expect(fetch).toHaveBeenCalledWith(
      '/api/workflows/workflow id/logs?limit=300&order=desc&before_id=42&after_id=7',
      undefined,
    )
  })

  it('requires an explicit true confirmation when installing detected LaTeX packages', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, installed: [], pdf: 'paper/main.pdf' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    await api.installLatexPackages('workflow', ['texpkg_0123456789abcdef0123456789abcdef'])

    expect(fetch).toHaveBeenCalledWith('/api/editor/workflow/latex/install-packages', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ request_ids: ['texpkg_0123456789abcdef0123456789abcdef'], confirmed: true }),
    }))
  })
})
