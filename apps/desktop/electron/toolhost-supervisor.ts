/**
 * toolhost-supervisor.ts
 *
 * Owns the machine's one ToolHost child (`python -m toolhost`). The app is the
 * lifecycle owner (what launchd/services were in the fork's earlier shape):
 * single instance, restart with bounded backoff on unexpected exit, graceful
 * stop with SIGKILL escalation. The child dials the gateway itself over WS —
 * Electron never touches the socket, and there is no child IPC yet, so the
 * supervisor's own liveness ('starting' → 'running' after the child stays up
 * 2s) is all the renderer gets.
 *
 * Dependency-free (no electron import): main.ts injects spawn, the runtime
 * resolver, env (process.env plus the LOCALRUN_* values), and the log sink.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'

import type { ToolhostRuntime } from './toolhost-runtime'
import { hiddenWindowsChildOptions } from './windows-child-options'

export type ToolhostState = 'disabled' | 'unconfigured' | 'starting' | 'running' | 'backoff' | 'stopped'

export interface ToolhostStatus {
  enabled: boolean
  state: ToolhostState
  pid: number | null
  attempts: number
  lastError: string | null
  nextRetryAt: number | null
}

export interface ToolhostSupervisorDeps {
  resolveRuntime: () => Promise<ToolhostRuntime | null>
  spawn: (command: string, args: readonly string[], options: SpawnOptions) => ChildProcess
  log: (message: string) => void
  /** process.env; they ride to the child verbatim. */
  env: NodeJS.ProcessEnv
  /** LOCALRUN_* bridge values, evaluated per spawn and merged over `env`. The
   *  token stays scoped to the ToolHost child instead of being published onto
   *  process.env, where every other child of the app (interactive shells the
   *  agent drives, helper spawns) would inherit it. Async-capable: a remote
   *  OAuth connection mints a single-use WS ticket per spawn, so the URL must
   *  be resolvable right at spawn time. */
  toolhostEnv?: () => Record<string, string> | Promise<Record<string, string>>
  platform?: NodeJS.Platform
  /** POSIX group signal (real: process.kill(-pgid)); injectable for tests. */
  killGroup?: (pgid: number, signal: NodeJS.Signals) => void
  /** Injectable clock for tests. */
  now?: () => number
  setTimer?: (callback: () => void, ms: number) => NodeJS.Timeout
  clearTimer?: (timer: NodeJS.Timeout) => void
  onStatus?: (status: ToolhostStatus) => void
}

export interface ToolhostSupervisor {
  setEnabled: (on: boolean) => Promise<ToolhostStatus>
  start: () => Promise<void>
  stop: () => Promise<void>
  getStatus: () => ToolhostStatus
  /** Subscribes to state changes (the IPC layer broadcasts); returns unsubscribe. */
  onStatusChanged: (listener: (status: ToolhostStatus) => void) => () => void
}

const BACKOFF_INITIAL_MS = 1_000
const BACKOFF_CAP_MS = 60_000
/** A child that stays up this long "earned" a backoff reset. */
const ALIVE_RESET_MS = 60_000
/** A child alive this long counts as running for the status surface. */
const RUNNING_AFTER_MS = 2_000
const KILL_ESCALATION_MS = 5_000

export function createToolhostSupervisor(deps: ToolhostSupervisorDeps): ToolhostSupervisor {
  const platform = deps.platform ?? process.platform
  const now = deps.now ?? Date.now
  const setTimer = deps.setTimer ?? ((callback: () => void, ms: number): NodeJS.Timeout => setTimeout(callback, ms))
  const clearTimer = deps.clearTimer ?? ((timer: NodeJS.Timeout): void => clearTimeout(timer))

  let enabled = false
  let child: ChildProcess | null = null
  let startedAt = 0
  let attempts = 0
  let lastError: string | null = null
  let backoffMs = 0
  let nextRetryAt: number | null = null
  let retryTimer: NodeJS.Timeout | null = null
  let runningTimer: NodeJS.Timeout | null = null
  let killTimer: NodeJS.Timeout | null = null
  let stopPromise: Promise<void> | null = null
  let startPromise: Promise<void> | null = null
  let stopping = false

  function state(): ToolhostState {
    if (!enabled) {
      return 'disabled'
    }

    if (lastError && !child && !retryTimer) {
      return 'unconfigured'
    }

    if (child) {
      return now() - startedAt >= RUNNING_AFTER_MS ? 'running' : 'starting'
    }

    return retryTimer ? 'backoff' : 'stopped'
  }

  const status = (): ToolhostStatus => ({
    attempts,
    enabled,
    lastError,
    nextRetryAt,
    pid: child?.pid ?? null,
    state: state()
  })

  let lastPublished = ''
  const listeners = new Set<(status: ToolhostStatus) => void>()

  const publish = (): void => {
    const next = status()
    const wire = JSON.stringify(next)

    if (wire !== lastPublished) {
      lastPublished = wire
      deps.onStatus?.(next)

      for (const listener of listeners) {
        listener(next)
      }
    }
  }

  const clearRetry = (): void => {
    if (retryTimer) {
      clearTimer(retryTimer)
      retryTimer = null
    }

    nextRetryAt = null
  }

  const streamLogs = (stream: NodeJS.ReadableStream | null): void => {
    if (!stream) {
      return
    }

    stream.setEncoding('utf8')
    stream.on('data', (chunk: string) => {
      for (const line of String(chunk).split('\n')) {
        if (line.trim()) {
          deps.log(`[toolhost] ${line}`)
        }
      }
    })
  }

  function scheduleBackoff(): void {
    backoffMs = backoffMs === 0 ? BACKOFF_INITIAL_MS : Math.min(backoffMs * 2, BACKOFF_CAP_MS)
    nextRetryAt = now() + backoffMs
    retryTimer = setTimer(() => {
      retryTimer = null
      nextRetryAt = null
      void start()
    }, backoffMs)
  }

  const onExit = (code: number | null, signal: string | null): void => {
    if (!child) {
      return
    }

    const aliveMs = now() - startedAt

    child = null
    stopPromise = null

    if (runningTimer) {
      clearTimer(runningTimer)
      runningTimer = null
    }

    if (killTimer) {
      clearTimer(killTimer)
      killTimer = null
    }

    if (!enabled || stopping) {
      publish()

      return
    }

    if (aliveMs >= ALIVE_RESET_MS) {
      backoffMs = 0
      attempts = 0
    }

    lastError = `toolhost exited (code=${code ?? 'null'} signal=${signal ?? 'null'})`
    deps.log(`[toolhost] exited after ${Math.round(aliveMs / 1000)}s (code=${code ?? 'null'} signal=${String(signal)})`)
    scheduleBackoff()
    publish()
  }

  async function start(): Promise<void> {
    if (child || retryTimer) {
      return
    }

    if (startPromise) {
      return startPromise
    }

    startPromise = doStart().finally(() => {
      startPromise = null
    })

    return startPromise
  }

  async function doStart(): Promise<void> {
    const runtime = await deps.resolveRuntime()

    // Re-check after the await: a concurrent start may have spawned already,
    // and a disable during the resolve must not resurrect the child.
    if (!enabled || child || retryTimer) {
      return
    }

    if (!runtime) {
      // A machine with no Hermes python: stop retrying until the next
      // setEnabled(true); nothing spawns and no timer is armed.
      lastError = 'no Hermes python runtime found'
      publish()

      return
    }

    attempts++
    lastError = null
    stopping = false

    try {
      const next = deps.spawn(
        runtime.command,
        runtime.args,
        // LOCALRUN_* values ride through toolhostEnv (scoped to this child, read
        // fresh so a Settings-panel save applies on the next retry); the
        // runtime's PYTHONPATH wins over an ambient one.
        hiddenWindowsChildOptions(
          {
            detached: platform !== 'win32',
            env: { ...deps.env, ...(await (deps.toolhostEnv?.() ?? {})), ...runtime.env },
            stdio: ['ignore', 'pipe', 'pipe']
          },
          platform === 'win32'
        ) as SpawnOptions
      )

      child = next
      startedAt = now()
      next.on('error', (error: Error) => {
        // ENOENT (python vanished after resolve) is terminal until re-enable;
        // any other spawn error restarts like an unexpected exit.
        if (child === next) {
          child = null

          if (runningTimer) {
            clearTimer(runningTimer)
            runningTimer = null
          }

          lastError = error.message

          if ((error as NodeJS.ErrnoException).code !== 'ENOENT') {
            scheduleBackoff()
          }
        }

        deps.log(`[toolhost] spawn failed: ${error.message}`)
        publish()
      })
      next.on('exit', onExit)
      streamLogs(next.stdout ?? null)
      streamLogs(next.stderr ?? null)
      runningTimer = setTimer(() => {
        runningTimer = null
        publish()
      }, RUNNING_AFTER_MS)
      deps.log(`[toolhost] spawning via ${runtime.label} (attempt ${attempts})`)
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
      deps.log(`[toolhost] spawn threw: ${lastError}`)
    }

    publish()
  }

  function signalChild(target: ChildProcess, signal: NodeJS.Signals): void {
    const killGroup = deps.killGroup ?? ((pgid: number, sig: NodeJS.Signals): boolean => process.kill(pgid, sig))

    try {
      // POSIX: the child is its own group leader (detached), so the negative
      // pid reaches the python's own children too (backend-child.ts pattern).
      if (platform !== 'win32' && Number.isInteger(target.pid)) {
        killGroup(-(target.pid as number), signal)

        return
      }
    } catch {
      // Group gone or not ours: fall through to the direct child.
    }

    try {
      target.kill(signal)
    } catch {
      // Already gone.
    }
  }

  function stop(): Promise<void> {
    clearRetry()

    if (!child) {
      stopPromise = null
      publish()

      return Promise.resolve()
    }

    if (stopPromise) {
      return stopPromise
    }

    stopping = true
    const target = child
    const { promise: exited, resolve } = Promise.withResolvers<void>()

    target.once('exit', () => resolve())
    killTimer = setTimer(() => {
      killTimer = null
      signalChild(target, 'SIGKILL')
    }, KILL_ESCALATION_MS)
    signalChild(target, 'SIGTERM')

    stopPromise = exited.then(() => {
      if (killTimer) {
        clearTimer(killTimer)
        killTimer = null
      }
    })

    publish()

    return stopPromise
  }

  async function setEnabled(on: boolean): Promise<ToolhostStatus> {
    if (on === enabled && (on ? child !== null || retryTimer !== null : child === null)) {
      return status()
    }

    enabled = on

    if (!on) {
      await stop()
      backoffMs = 0
      attempts = 0
      stopping = false
    } else {
      clearRetry()
      await start()
    }

    publish()

    return status()
  }

  return {
    getStatus: status,
    onStatusChanged: listener => {
      listeners.add(listener)

      return () => listeners.delete(listener)
    },
    setEnabled,
    start,
    stop
  }
}
