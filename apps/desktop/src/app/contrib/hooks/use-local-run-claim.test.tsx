import { renderHook } from '@testing-library/react'
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { pluginRest } from '@/api/plugins'
import { $toolhostStatus } from '@/store/toolhost'

import { useLocalRunSessionClaim } from './use-local-run-claim'

vi.mock('@/api/plugins', () => ({ pluginRest: vi.fn() }))

interface DeviceRow {
  device_id: string
  online: boolean
}

const RUNNING = { attempts: 0, enabled: true, lastError: null, nextRetryAt: null, pid: 7, state: 'running' as const }

let claimed: null | string = null
let devices: DeviceRow[] = []
let getDeviceId = vi.fn(async (): Promise<null | string> => 'dev-a')
const rest = vi.mocked(pluginRest)

const posts = () => rest.mock.calls.filter(([, , opts]) => opts?.method === 'POST').map(([, , opts]) => opts?.body)

beforeEach(() => {
  vi.useFakeTimers()
  claimed = null
  devices = []
  getDeviceId = vi.fn(async () => 'dev-a')
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = { toolhost: { getDeviceId: () => getDeviceId() } }
  rest.mockImplementation(async (_plugin: string, path: string, opts?: { method?: string }) => {
    if (opts?.method === 'POST') {
      return { ok: true }
    }

    return path.startsWith('/devices/claim') ? { claimed } : { devices }
  })
  $toolhostStatus.set(RUNNING)
})

afterEach(() => {
  vi.useRealTimers()
  rest.mockReset()
  $toolhostStatus.set(null)
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

const settle = () => act(() => vi.advanceTimersByTimeAsync(0))

describe('useLocalRunSessionClaim', () => {
  it('claims nothing while this device is missing or offline, then claims once it comes online', async () => {
    devices = [{ device_id: 'dev-a', online: false }]
    renderHook(() => useLocalRunSessionClaim({ enabled: true, sessionKey: 's1' }))
    await settle()
    expect(posts()).toEqual([])

    devices = [{ device_id: 'dev-a', online: true }]
    await act(() => vi.advanceTimersByTimeAsync(1000))

    expect(posts()).toEqual([{ device_id: 'dev-a', session_key: 's1' }])
  })

  it('stops retrying after a bounded number of attempts', async () => {
    renderHook(() => useLocalRunSessionClaim({ enabled: true, sessionKey: 's1' }))
    await act(() => vi.advanceTimersByTimeAsync(120_000))
    const reads = rest.mock.calls.length

    await act(() => vi.advanceTimersByTimeAsync(120_000))

    expect(rest.mock.calls.length).toBe(reads)
    expect(posts()).toEqual([])
  })

  it('re-claims a session claimed by another (offline) device, but not one already claimed here', async () => {
    devices = [
      { device_id: 'dev-a', online: true },
      { device_id: 'dev-b', online: false }
    ]
    claimed = 'dev-b'

    const { rerender } = renderHook(({ sessionKey }) => useLocalRunSessionClaim({ enabled: true, sessionKey }), {
      initialProps: { sessionKey: 's1' }
    })

    await settle()
    expect(posts()).toEqual([{ device_id: 'dev-a', session_key: 's1' }])

    claimed = 'dev-a'
    rerender({ sessionKey: 's2' })
    await settle()
    expect(posts()).toHaveLength(1)
  })

  it('waits for the ToolHost to run, then claims', async () => {
    devices = [{ device_id: 'dev-a', online: true }]
    $toolhostStatus.set({ ...RUNNING, state: 'starting' })
    renderHook(() => useLocalRunSessionClaim({ enabled: true, sessionKey: 's1' }))
    await settle()
    expect(rest).not.toHaveBeenCalled()

    await act(async () => {
      $toolhostStatus.set(RUNNING)
    })
    await settle()

    expect(posts()).toEqual([{ device_id: 'dev-a', session_key: 's1' }])
  })

  it('never posts after unmount or for a session the window left', async () => {
    devices = [{ device_id: 'dev-a', online: true }]
    const first = Promise.withResolvers<null | string>()
    getDeviceId.mockImplementationOnce(() => first.promise)

    const { rerender, unmount } = renderHook(({ sessionKey }) => useLocalRunSessionClaim({ enabled: true, sessionKey }), {
      initialProps: { sessionKey: 's1' }
    })

    rerender({ sessionKey: 's2' })
    await settle()
    first.resolve('dev-a')
    await settle()
    expect(posts()).toEqual([{ device_id: 'dev-a', session_key: 's2' }])

    const late = Promise.withResolvers<null | string>()
    getDeviceId.mockImplementationOnce(() => late.promise)
    rerender({ sessionKey: 's3' })
    unmount()
    late.resolve('dev-a')
    await settle()

    expect(posts()).toHaveLength(1)
  })
})
