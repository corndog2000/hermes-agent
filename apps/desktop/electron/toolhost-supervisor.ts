/**
 * toolhost-supervisor.ts
 *
 * Owns the machine's one ToolHost child (`python -m toolhost`). The app is the
 * lifecycle owner (what launchd/services were in the fork's earlier shape):
 * single instance, restart with bounded backoff on unexpected exit, and the
 * backend's stop convention (backend-child.ts: POSIX group SIGTERM, Windows
 * tree-kill, SIGKILL escalation) so the agent's shells and browsers the child
 * spawned die with it. The child dials the gateway itself over WS — Electron
 * never touches the socket. Its stdio is the local prompt channel
 * (toolhost-prompts.ts): channel lines on stdout carry its questions, answers
 * go back on stdin; every other line, stderr included, goes to the log.
 *
 * Dependency-free (no electron import): main injects spawn, the runtime
 * resolver, the child env, the prompt broker, the tree-kill and the log sink.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'

import { stopBackendChild, type StopBackendChildDeps, waitForBackendExit } from './backend-child'
import type { ToolhostPromptBroker, ToolhostPromptSession } from './toolhost-prompts'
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
  /** This machine's persisted ToolHost device id, once known. */
  deviceId: string | null
  /** The host of the gateway the child follows; null with nowhere to dial. */
  gateway: string | null
}

export interface ToolhostSupervisorDeps {
  resolveRuntime: () => Promise<ToolhostRuntime | null>
  spawn: (command: string, args: readonly string[], options: SpawnOptions) => ChildProcess
  log: (message: string) => void
  /** The child's base env (main's backend env contract); rides verbatim. */
  env: NodeJS.ProcessEnv
  /** LOCALRUN_* bridge values, evaluated per spawn and merged over `env`, so a
   *  remote OAuth connection can mint a single-use WS ticket right at spawn.
   *  null means there is nowhere to dial: the supervisor settles at
   *  'unconfigured' instead of respawning a child that can only exit. */
  toolhostEnv?: () => Promise<Record<string, string> | null> | Record<string, string> | null
  /** Windows tree-kill (main's `taskkill /T /F`). */
  forceKillProcessTree: (pid: number) => void
  platform?: NodeJS.Platform
  /** POSIX group signal (real: process.kill(-pgid)); injectable for tests. */
  killGroup?: (pgid: number, signal: string) => void
  /** Injectable clock for tests. */
  now?: () => number
  setTimer?: (callback: () => void, ms: number) => NodeJS.Timeout
  clearTimer?: (timer: NodeJS.Timeout) => void
  onStatus?: (status: ToolhostStatus) => void
  /** The local prompt channel; each spawn opens a session on it. */
  prompts: ToolhostPromptBroker
}

export interface ToolhostSupervisor {
  setEnabled: (on: boolean) => Promise<ToolhostStatus>
  start: () => Promise<void>
  stop: () => Promise<void>
  /** Stop and respawn when enabled, so a fresh env reaches the child. */
  restart: () => Promise<void>
  getStatus: () => ToolhostStatus
  /** Subscribes to state changes (the IPC layer broadcasts); returns unsubscribe. */
  onStatusChanged: (listener: (status: ToolhostStatus) => void) => () => void
  /** Record the device id / followed gateway; publishes when either changes. */
  setIdentity: (identity: Partial<Pick<ToolhostStatus, 'deviceId' | 'gateway'>>) => void
}

const BACKOFF_INITIAL_MS = 1_000
const BACKOFF_CAP_MS = 60_000
/** A child that stays up this long "earned" a backoff reset. */
const ALIVE_RESET_MS = 60_000
/** A child alive this long counts as running for the status surface. */
const RUNNING_AFTER_MS = 2_000
const KILL_ESCALATION_MS = 5_000

/** A longer unterminated stdout/stderr line is dropped rather than buffered. */
const MAX_LINE_CHARS = 1 << 20

/** The per-spawn channel nonce and a WS ticket are live secrets: keep them out of the log. */
const redactLine = (line: string, nonce: string): string =>
  line.split(nonce).join('<nonce>').replace(/(hermes-gateway-ticket\.)[^\s,'"]+/g, '$1<redacted>')

export function createToolhostSupervisor(deps: ToolhostSupervisorDeps): ToolhostSupervisor {
  const platform = deps.platform ?? process.platform
  const now = deps.now ?? Date.now
  const setTimer = deps.setTimer ?? ((callback: () => void, ms: number): NodeJS.Timeout => setTimeout(callback, ms))
  const clearTimer = deps.clearTimer ?? ((timer: NodeJS.Timeout): void => clearTimeout(timer))

  const killDeps: StopBackendChildDeps = {
    forceKillProcessTree: deps.forceKillProcessTree,
    isWindows: platform === 'win32',
    ...(deps.killGroup ? { killGroup: deps.killGroup } : {})
  }

  let enabled = false
  let child: ChildProcess | null = null
  let startedAt = 0
  let attempts = 0
  let lastError: string | null = null
  let backoffMs = 0
  let nextRetryAt: number | null = null
  let retryTimer: NodeJS.Timeout | null = null
  let runningTimer: NodeJS.Timeout | null = null
  let stopPromise: Promise<void> | null = null
  let startPromise: Promise<void> | null = null
  /** Bumped by every stop(): an in-flight start from an older generation must
   *  not spawn after its awaits (disable/quit landed meanwhile). */
  let generation = 0
  let startGeneration = -1
  let stopping = false
  /** The running child's end of the prompt channel. */
  let session: ToolhostPromptSession | null = null
  const identity: Pick<ToolhostStatus, 'deviceId' | 'gateway'> = { deviceId: null, gateway: null }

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
    deviceId: identity.deviceId,
    enabled,
    gateway: identity.gateway,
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

  const clearRunning = (): void => {
    if (runningTimer) {
      clearTimer(runningTimer)
      runningTimer = null
    }
  }

  /** The child's channel is gone with it: withdraw the questions it raised. */
  const closeSession = (): void => {
    session?.close()
    session = null
  }

  /** Whole lines, however the chunks split them. */
  const streamLines = (stream: NodeJS.ReadableStream | null, onLine: (line: string) => void): void => {
    if (!stream) {
      return
    }

    let carry = ''

    stream.setEncoding('utf8')
    stream.on('data', (chunk: string) => {
      const lines = (carry + String(chunk)).split('\n')

      carry = lines.pop() ?? ''

      if (carry.length > MAX_LINE_CHARS) {
        deps.log('[toolhost] dropped an over-long output line')
        carry = ''
      }

      for (const line of lines) {
        onLine(line.replace(/\r$/, ''))
      }
    })
    stream.on('end', () => {
      if (carry) {
        onLine(carry)
        carry = ''
      }
    })
  }

  function attachStdio(next: ChildProcess, channel: ToolhostPromptSession): void {
    const logLine = (line: string): void => {
      if (line.trim()) {
        deps.log(`[toolhost] ${redactLine(line, channel.nonce)}`)
      }
    }

    next.stdin?.on('error', (error: Error) => deps.log(`[toolhost] prompt channel write failed: ${error.message}`))
    streamLines(next.stdout ?? null, line => {
      if (!channel.receive(line)) {
        logLine(line)
      }
    })
    streamLines(next.stderr ?? null, logLine)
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
    clearRunning()
    closeSession()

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
    if (startPromise) {
      if (startGeneration === generation) {
        return startPromise
      }

      // A stale attempt (a stop landed during its awaits) aborts on its own;
      // let it settle, then start fresh.
      await startPromise

      return start()
    }

    if (!enabled || child || retryTimer) {
      return
    }

    const gen = generation

    startGeneration = gen
    startPromise = doStart(gen).finally(() => {
      startPromise = null
    })

    return startPromise
  }

  const superseded = (gen: number): boolean => gen !== generation || !enabled || child !== null || retryTimer !== null

  function spawnChild(runtime: ToolhostRuntime, extra: Record<string, string>): void {
    attempts++
    lastError = null
    stopping = false

    let target: ChildProcess | null = null

    const channel = deps.prompts.open(line => {
      const stdin = target?.stdin

      if (stdin?.writable) {
        stdin.write(line)
      }
    })

    session = channel

    // The runtime's PYTHONPATH wins over an ambient one; the channel nonce
    // reaches this child alone.
    const next = deps.spawn(
      runtime.command,
      runtime.args,
      hiddenWindowsChildOptions(
        {
          detached: platform !== 'win32',
          env: { ...deps.env, ...extra, ...runtime.env, LOCALRUN_PROMPT_NONCE: channel.nonce },
          stdio: ['pipe', 'pipe', 'pipe']
        },
        platform === 'win32'
      ) as SpawnOptions
    )

    target = next
    child = next
    startedAt = now()
    next.on('error', (error: Error) => {
      // ENOENT (python vanished after resolve) is terminal until re-enable;
      // any other spawn error restarts like an unexpected exit.
      if (child === next) {
        child = null
        clearRunning()
        closeSession()
        lastError = error.message

        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') {
          scheduleBackoff()
        }
      }

      deps.log(`[toolhost] spawn failed: ${error.message}`)
      publish()
    })
    next.on('exit', onExit)
    attachStdio(next, channel)
    runningTimer = setTimer(() => {
      runningTimer = null
      publish()
    }, RUNNING_AFTER_MS)
    deps.log(`[toolhost] spawning via ${runtime.label} (attempt ${attempts})`)
  }

  async function doStart(gen: number): Promise<void> {
    const runtime = await deps.resolveRuntime()

    if (superseded(gen)) {
      return
    }

    if (!runtime) {
      // A machine with no Hermes python: stop retrying until the next
      // setEnabled(true); nothing spawns and no timer is armed.
      lastError = 'no Hermes python runtime found'
      publish()

      return
    }

    try {
      // Fresh per spawn, so a Settings save or a connection switch lands on the
      // next attempt. Re-checked after: the ticket mint and token refresh are
      // network awaits, and a disable or quit landing meanwhile wins.
      const extra = deps.toolhostEnv ? await deps.toolhostEnv() : {}

      if (superseded(gen)) {
        return
      }

      if (extra === null) {
        lastError = 'no gateway to follow: connect to a gateway first'
      } else {
        spawnChild(runtime, extra)
      }
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
      deps.log(`[toolhost] spawn threw: ${lastError}`)
    }

    publish()
  }

  function stop(): Promise<void> {
    generation++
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

    stopBackendChild(target, killDeps)
    stopPromise = waitForBackendExit(target, killDeps, KILL_ESCALATION_MS).catch((error: unknown) => {
      deps.log(`[toolhost] ${error instanceof Error ? error.message : String(error)}`)
    })

    publish()

    return stopPromise
  }

  async function restart(): Promise<void> {
    if (!enabled) {
      return
    }

    await stop()
    await start()
  }

  async function setEnabled(on: boolean): Promise<ToolhostStatus> {
    const live = child !== null || retryTimer !== null || (startPromise !== null && startGeneration === generation)

    if (on === enabled && (on ? live : child === null)) {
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
    restart,
    setEnabled,
    setIdentity: next => {
      Object.assign(identity, next)
      publish()
    },
    start,
    stop
  }
}
