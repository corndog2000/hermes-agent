import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: vi.fn() }))

const ENABLED = { attempts: 0, enabled: true, lastError: null, nextRetryAt: null, pid: null, state: 'running' as const }

const bridge = {
  browserCheck: vi.fn(async () => {
    throw new Error('No Hermes Python runtime on this machine')
  }),
  computerUseCheck: vi.fn(async () => {
    throw new Error('probe exited 1')
  }),
  getConfig: vi.fn(async () => ({ enabled: true, tokenSet: true, wsUrl: '' })),
  getDeviceId: vi.fn(async () => null),
  getStatus: vi.fn(async () => ENABLED),
  onBrowserProgress: () => () => undefined,
  onComputerUseEvent: () => () => undefined,
  onStatus: () => () => undefined,
  setConfig: vi.fn(async () => ({ enabled: true, tokenSet: false, wsUrl: '' }))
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

  it('never shows the token, only whether one is saved, and clears it on request', async () => {
    await renderPanel()

    expect(await screen.findByText('A token is saved on this machine.')).toBeTruthy()
    expect(screen.getByPlaceholderText('Enter a new token to replace the saved one')).toHaveProperty('value', '')
    expect(screen.queryByText(/PID/)).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Clear token' }))

    await waitFor(() => expect(bridge.setConfig).toHaveBeenCalledWith({ token: '' }))
    expect(await screen.findByText('No token saved.')).toBeTruthy()
  })
})
