import type { ChildProcess } from 'node:child_process'
import { EventEmitter } from 'node:events'

import { describe, expect, it } from 'vitest'

import { createToolhostOwnership } from './toolhost-ownership'

function setup(markers: Map<number, string>) {
  let file: string | null = null
  const killed: number[] = []

  const ownership = createToolhostOwnership({
    killTree: pid => void killed.push(pid),
    log: () => undefined,
    processStartMarker: async pid => {
      const marker = markers.get(pid)

      if (!marker) {
        throw Object.assign(new Error('gone'), { code: 'ESRCH' })
      }

      return marker
    },
    read: () => file,
    write: contents => {
      file = contents
    }
  })

  return { killed, ownership, records: () => (file ? JSON.parse(file).backends : []) }
}

describe('toolhost ownership', () => {
  it('reaps a child a crashed launch left running', async () => {
    const markers = new Map([
      [process.pid, 'parent-1'],
      [4242, 'child-1']
    ])

    const crashed = setup(markers)

    await crashed.ownership.track(Object.assign(new EventEmitter(), { exitCode: null, pid: 4242, signalCode: null }) as unknown as ChildProcess)
    expect(crashed.records()).toHaveLength(1)

    // Next launch: the old Electron parent is gone, the child still runs.
    markers.set(process.pid, 'parent-2')
    await crashed.ownership.reapOrphans()
    expect(crashed.killed).toEqual([4242])
    expect(crashed.records()).toEqual([])
  })

  it('drops the record when the child exits normally', async () => {
    const owned = setup(new Map([[process.pid, 'parent-1'], [4242, 'child-1']]))
    const child = Object.assign(new EventEmitter(), { exitCode: null, pid: 4242, signalCode: null })

    await owned.ownership.track(child as unknown as ChildProcess)
    child.emit('exit', 0, null)
    expect(owned.records()).toEqual([])
  })
})
