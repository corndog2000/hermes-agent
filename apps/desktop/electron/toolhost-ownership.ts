/**
 * toolhost-ownership.ts
 *
 * Crash-safe ownership of the ToolHost child. An Electron crash skips the quit
 * teardown, and the child (detached on POSIX; on Windows children never die
 * with their parent) keeps dialing with this machine's persisted device id.
 * The next launch's child would then evict it at the gateway and be evicted
 * back. So every spawn is recorded through backend-ownership.ts's registry in
 * its own file (the backends' file matches records to `hermes serve` command
 * lines, which would silently drop these), and the next launch reaps a record
 * whose process still carries the recorded start marker and whose Electron
 * parent is gone.
 */

import type { ChildProcess } from 'node:child_process'
import { randomUUID } from 'node:crypto'

import { type BackendIdentity, createBackendOwnership } from './backend-ownership'

export interface ToolhostOwnershipDeps {
  read: () => string | null
  write: (contents: string) => void
  /** backend-claim.ts's probe; throws with code ESRCH/ENOENT for a gone pid. */
  processStartMarker: (pid: number) => Promise<string>
  /** Kill one recorded process tree (Windows taskkill /T /F, POSIX group SIGTERM). */
  killTree: (pid: number) => void
  log: (message: string) => void
}

export interface ToolhostOwnership {
  /** Record a fresh child; the record is dropped when it exits. */
  track: (child: ChildProcess) => Promise<void>
  /** Launch step: stop children a crashed predecessor left running. */
  reapOrphans: () => Promise<void>
}

const errorMessage = (error: unknown): string => (error instanceof Error ? error.message : String(error))

export function createToolhostOwnership(deps: ToolhostOwnershipDeps): ToolhostOwnership {
  /** true: same incarnation; false: gone or reused; undefined: probe failed. */
  const sameProcess = async (pid: number, startMarker: string): Promise<boolean | undefined> => {
    try {
      return (await deps.processStartMarker(pid)) === startMarker
    } catch (error) {
      const code = error && typeof error === 'object' && 'code' in error ? error.code : undefined

      return code === 'ESRCH' || code === 'ENOENT' ? false : undefined
    }
  }

  const registry = createBackendOwnership({
    matchesIdentity: identity => sameProcess(identity.pid, identity.startMarker),
    matchesParent: async entry =>
      entry.parentPid && entry.parentStartMarker ? sameProcess(entry.parentPid, entry.parentStartMarker) : undefined,
    stop: identity => deps.killTree(identity.pid),
    store: { read: deps.read, write: deps.write }
  })

  const release = (identity: BackendIdentity): void => {
    try {
      registry.release(identity)
    } catch (error) {
      deps.log(`[toolhost] ownership release failed: ${errorMessage(error)}`)
    }
  }

  return {
    async reapOrphans(): Promise<void> {
      try {
        const reaped = await registry.reapOrphans()

        if (reaped.length > 0) {
          deps.log(`[toolhost] reaped orphaned ToolHost PID(s): ${reaped.join(', ')}`)
        }
      } catch (error) {
        deps.log(`[toolhost] orphan reap failed: ${errorMessage(error)}`)
      }
    },

    async track(child: ChildProcess): Promise<void> {
      const pid = child.pid

      if (pid === undefined) {
        return
      }

      let identity: BackendIdentity | null = null
      let exited = false

      child.once('exit', () => {
        exited = true

        if (identity) {
          release(identity)
        }
      })

      try {
        const [startMarker, parentStartMarker] = await Promise.all([
          deps.processStartMarker(pid),
          deps.processStartMarker(process.pid)
        ])

        if (exited) {
          return
        }

        const claimed = { nonce: randomUUID(), pid, profile: 'toolhost', startMarker }

        await registry.claim({ ...claimed, parentPid: process.pid, parentStartMarker })
        identity = claimed

        if (exited) {
          release(claimed)
        }
      } catch (error) {
        deps.log(`[toolhost] ownership record failed for PID ${pid}: ${errorMessage(error)}`)
      }
    }
  }
}
