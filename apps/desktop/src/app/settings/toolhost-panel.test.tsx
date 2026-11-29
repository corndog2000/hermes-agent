import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: vi.fn() }))

const ENABLED = {
  attempts: 0,
  deviceId: 'dev-a',
  enabled: true,
  gateway: 'hg.example.com',
  lastError: null,
  nextRetryAt: null,
  pid: null,
  state: 'running' as const
}

const bridge = {
  browserCheck: vi.fn(async () => {
    throw new Error('No Hermes Python runtime on this machine')
  }),
  computerUseCheck: vi.fn(async () => {
    throw new Error('probe exited 1')
  }),
  getConfig: vi.fn(async () => ({ confirm: 'changes', enabled: true })),
  getDeviceId: vi.fn(async () => 'dev-a'),
  getPrompts: vi.fn(async () => []),
  getStatus: vi.fn(async () => ENABLED),
  onBrowserProgress: () => () => undefined,
  onComputerUseEvent: () => () => undefined,
  onPrompt: () => () => undefined,
  onPromptWithdrawn: () => () => undefined,
  onStatus: () => () => undefined,
  setConfig: vi.fn(async (patch: { confirm?: string }) => ({ confirm: patch.confirm ?? 'changes', enabled: true }))
}

// The store binds the preload bridge at module load: install it, then import.
async function renderPanel() {
  vi.resetModules()
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = { toolhost: bridge }
  const { ToolhostPanel } = await import('./toolhost-panel')

  render(<ToolhostPanel />)
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

describe('ToolhostPanel', () => {
  it('a failed dependency probe is not retried until the user asks', async () => {
    await renderPanel()

    expect(await screen.findByText('No Hermes Python runtime on this machine')).toBeTruthy()
    expect(await screen.findByText('probe exited 1')).toBeTruthy()
    // One macrotask: a re-probe would be scheduled by the `checking` flip that just painted the error.
    await act(() => new Promise(resolve => setTimeout(resolve, 0)))
    expect(bridge.browserCheck).toHaveBeenCalledTimes(1)
    expect(bridge.computerUseCheck).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getAllByRole('button', { name: 'Retry check' })[0])
    await waitFor(() => expect(bridge.browserCheck).toHaveBeenCalledTimes(2))
  })

  it('names the gateway it follows and persists the confirm mode through setConfig', async () => {
    await renderPanel()

    expect(await screen.findByText('Follows your primary connection: hg.example.com')).toBeTruthy()
    expect(screen.getByText(/never sent to the gateway/)).toBeTruthy()
    expect(screen.queryByText(/PID/)).toBeNull()

    // jsdom lacks scrollIntoView, which Radix Select calls when it opens.
    Element.prototype.scrollIntoView = vi.fn()
    const trigger = await screen.findByRole('combobox', { name: 'Ask before running' })
    await act(async () => {
      fireEvent.click(trigger)
    })
    await act(async () => {
      fireEvent.click(await screen.findByRole('option', { name: 'Every tool call' }))
    })

    await waitFor(() => expect(bridge.setConfig).toHaveBeenCalledWith({ confirm: 'all' }))
  })
})
