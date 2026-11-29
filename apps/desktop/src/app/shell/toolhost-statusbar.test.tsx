import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { $toolhostStatus } from '@/store/toolhost'

import { useToolhostStatusbarItem } from './toolhost-statusbar'

const BASE = {
  attempts: 0,
  deviceId: null,
  enabled: true,
  gateway: null,
  lastError: null,
  nextRetryAt: null,
  pid: null,
  state: 'stopped' as const
}

afterEach(() => {
  $toolhostStatus.set(null)
})

describe('useToolhostStatusbarItem', () => {
  it('is hidden while the feature is disabled', () => {
    $toolhostStatus.set({ ...BASE, enabled: false })
    const { result } = renderHook(() => useToolhostStatusbarItem())

    expect(result.current.hidden).toBe(true)
  })

  it('names the restart attempt and the last error while backing off', () => {
    const { result } = renderHook(() => useToolhostStatusbarItem())

    act(() => $toolhostStatus.set({ ...BASE, attempts: 3, lastError: 'gateway refused the token', state: 'backoff' }))

    expect(result.current.hidden).toBe(false)
    expect(result.current.title).toContain('attempt 3')
    expect(result.current.title).toContain('gateway refused the token')
  })

  it('shows the PID only when the supervisor reported one', () => {
    const { result } = renderHook(() => useToolhostStatusbarItem())

    act(() => $toolhostStatus.set({ ...BASE, state: 'running' }))
    expect(result.current.title).not.toContain('PID')

    act(() => $toolhostStatus.set({ ...BASE, pid: 4242, state: 'running' }))
    expect(result.current.title).toContain('PID 4242')
  })
})
