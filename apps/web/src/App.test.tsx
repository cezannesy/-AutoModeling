import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { App } from './App'

vi.mock('./store', () => ({
  useAppStore: () => ({ templates: [], workflows: [], loading: false, loadTemplates: vi.fn(), loadWorkflows: vi.fn() }),
}))

describe('application shell', () => {
  beforeEach(() => window.localStorage.clear())
  afterEach(() => cleanup())

  it('requires explicit acceptance on every application mount', async () => {
    window.localStorage.setItem('amodeling.disclaimer.v1', 'accepted')
    render(<MemoryRouter initialEntries={['/']}><App /></MemoryRouter>)
    const enter = await screen.findByRole('button', { name: '同意并继续' })
    expect(screen.getByRole('dialog', { name: '使用须知与责任声明' })).toBeInTheDocument()
    expect(enter).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(enter)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('renders the redesigned primary navigation after acceptance', async () => {
    render(<MemoryRouter initialEntries={['/']}><App /></MemoryRouter>)
    fireEvent.click(await screen.findByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: '同意并继续' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByRole('link', { name: '工作流' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '新建' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '设置' })).toBeInTheDocument()
    expect(screen.getByText('AModeling')).toBeInTheDocument()
  })
})
