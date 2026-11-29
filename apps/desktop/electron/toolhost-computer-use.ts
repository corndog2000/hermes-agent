/**
 * toolhost-computer-use.ts
 *
 * The Computer-Use onboarding probe (P5): asks the machine's Hermes python
 * (`python -m toolhost computer-use check|install|grant`) what `computer_use`
 * still needs — the pinned cua-driver binary (pm), the macOS TCC grants
 * (Accessibility + Screen Recording, prompted through `cua-driver permissions
 * grant`), and the Linux Wayland caveat (detect + warn). Electron never talks
 * to pm or cua-driver itself; the ToolHost CLI answers in the same runtime the
 * ToolHost child drives computer_use in, so "ready" here means ready for real.
 *
 * Dependency-free (no electron import), injectable spawn + runtime resolver,
 * same shape as browser-deps.ts.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'

import type { ToolhostRuntime } from './toolhost-runtime'
import { hiddenWindowsChildOptions } from './windows-child-options'

/** One doctor check row (mirrors permissions.computer_use_status checks). */
export interface ComputerUseCheck {
  label: string
  status: string
  message: string
}

/** The JSON `toolhost computer-use check` prints (mirrors toolhost/computer_use_deps.check_report). */
export interface ComputerUseReport {
  platform: string
  platform_supported: boolean
  backend: string
  installed: boolean
  version: string | null
  ready: boolean | null
  can_grant: boolean
  accessibility: boolean | null
  screen_recording: boolean | null
  display_server: 'none' | 'wayland' | 'x11' | null
  native_wayland: boolean
  warnings: string[]
  checks: ComputerUseCheck[]
  store_root: string | null
  free_bytes: number | null
  estimated_bytes: number
  missing: string[]
  error: string | null
}

/** Live events while install/grant run: pm progress, or the grant CLI's output lines. */
export type ComputerUseEvent =
  | { kind: 'progress'; package: string; stage: string; done: number; total: number; label: string }
  | { kind: 'grant_line'; line: string }

export interface ComputerUseDeps {
  resolveRuntime: () => Promise<ToolhostRuntime | null>
  spawn: (command: string, args: readonly string[], options: SpawnOptions) => ChildProcess
  env: NodeJS.ProcessEnv
  log: (message: string) => void
  checkTimeoutMs?: number
}

export interface ComputerUseManager {
  check(): Promise<ComputerUseReport>
  install(): Promise<ComputerUseReport>
  /** macOS only: run the driver's permission-grant flow, streaming its output. */
  grant(): Promise<ComputerUseReport>
  /** Subscribe to live install/grant events; returns the unsubscribe. */
  onEvent(listener: (event: ComputerUseEvent) => void): () => void
  /** Kill a running install/grant (app teardown); a no-op otherwise. */
  stop(): void
}

const DEFAULT_CHECK_TIMEOUT_MS = 60_000
const STDERR_TAIL_CHARS = 2000

interface RunResult {
  code: number | null
  stdout: string
  stderr: string
}

function parseReport(raw: string): ComputerUseReport | null {
  try {
    const value = JSON.parse(raw) as Partial<ComputerUseReport>

    if (typeof value.installed === 'boolean' && Array.isArray(value.missing) && 'ready' in value) {
      return value as ComputerUseReport
    }
  } catch {
    // fall through
  }

  return null
}

export function createComputerUseManager(deps: ComputerUseDeps): ComputerUseManager {
  const checkTimeoutMs = deps.checkTimeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS
  const listeners = new Set<(event: ComputerUseEvent) => void>()
  let runningChild: ChildProcess | null = null
  let running = false
  let checking = false
  /** Bumped by stop(): a run still resolving its runtime must not spawn after. */
  let stops = 0

  const emit = (event: ComputerUseEvent): void => {
    for (const listener of listeners) {
      listener(event)
    }
  }

  async function spawnComputerUse(argv: string[], onEvent?: (event: Record<string, unknown>) => void): Promise<RunResult> {
    const stopsBefore = stops
    const runtime = await deps.resolveRuntime()

    if (stops !== stopsBefore) {
      throw new Error('The Computer Use probe was stopped.')
    }

    if (!runtime) {
      throw new Error('No Hermes Python runtime on this machine — install Hermes Desktop or point the ToolHost at a source checkout first.')
    }

    const { promise, resolve, reject } = Promise.withResolvers<RunResult>()
    let child: ChildProcess

    try {
      child = deps.spawn(runtime.command, [...runtime.args, ...argv], hiddenWindowsChildOptions({
        cwd: undefined,
        env: { ...deps.env, ...runtime.env },
        stdio: ['ignore', 'pipe', 'pipe']
      }))
    } catch (error) {
      reject(new Error(`Could not launch the Computer Use probe (${runtime.command}): ${error instanceof Error ? error.message : String(error)}`))

      return promise
    }

    let stdout = ''
    let stderr = ''
    let lineRemainder = ''
    const subcommand = argv[1]

    // Only `check` gets a deadline; installs and the macOS grant flow (which
    // waits on the user in System Settings) run until they end or the app stops them.
    const timer = subcommand === 'check'
      ? setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('The Computer Use check timed out after 60s.'))
        }, checkTimeoutMs)
      : undefined

    child.stdout?.on('data', chunk => {
      const text = String(chunk)
      stdout += text

      if (!onEvent) {
        return
      }

      // JSONL, one object per line; a chunk may split mid-line, so carry the tail.
      const lines = (lineRemainder + text).split('\n')
      lineRemainder = lines.pop() ?? ''

      for (const line of lines) {
        const trimmed = line.trim()

        if (!trimmed.startsWith('{')) {
          continue
        }

        try {
          onEvent(JSON.parse(trimmed) as Record<string, unknown>)
        } catch {
          // Non-JSON noise on stdout: the final parse still gets it via `stdout`.
        }
      }
    })
    child.stderr?.on('data', chunk => {
      stderr += String(chunk)
    })
    child.on('error', error => {
      clearTimeout(timer)
      reject(new Error(`The Computer Use probe failed to start: ${error.message}`))
    })
    child.on('close', code => {
      clearTimeout(timer)

      if (runningChild === child) {
        runningChild = null
      }

      resolve({ code, stderr: stderr.slice(-STDERR_TAIL_CHARS), stdout })
    })

    if (subcommand === 'install' || subcommand === 'grant') {
      runningChild = child
    }

    return await promise
  }

  function handleEvent(event: Record<string, unknown>, outcome: { error?: string; report?: ComputerUseReport }): void {
    if (event.event === 'progress') {
      emit({
        done: Number(event.done ?? 0),
        kind: 'progress',
        label: String(event.label ?? ''),
        package: String(event.package ?? ''),
        stage: String(event.stage ?? ''),
        total: Number(event.total ?? 0)
      })
    } else if (event.event === 'grant_line') {
      emit({ kind: 'grant_line', line: String(event.line ?? '') })
    } else if (event.event === 'error') {
      outcome.error = String(event.error ?? '')
    } else if (event.event === 'report') {
      outcome.report = event as unknown as ComputerUseReport
    }
  }

  async function runLong(subcommand: 'grant' | 'install'): Promise<ComputerUseReport> {
    // Set before the first await: two back-to-back calls (double click, two
    // windows) must not both reach the spawn.
    if (running) {
      throw new Error('A Computer Use install or grant is already running.')
    }

    running = true

    try {
      const outcome: { error?: string; report?: ComputerUseReport } = {}
      const result = await spawnComputerUse(['computer-use', subcommand], event => handleEvent(event, outcome))

      if (!outcome.report) {
        const detail = outcome.error || result.stderr.trim().slice(-400) || `The ${subcommand} exited with code ${result.code ?? 'unknown'}.`
        deps.log(`[toolhost] computer-use ${subcommand} failed (code ${result.code}): ${detail}`)
        throw new Error(detail)
      }

      return outcome.report
    } finally {
      running = false
    }
  }

  return {
    async check(): Promise<ComputerUseReport> {
      if (checking) {
        throw new Error('A Computer Use check is already running.')
      }

      checking = true

      try {
        const result = await spawnComputerUse(['computer-use', 'check'])
        const report = parseReport(result.stdout.trim())

        if (!report) {
          deps.log(`[toolhost] computer-use check unparseable (code ${result.code}): ${result.stderr}`)
          throw new Error(`The Computer Use check failed${result.stderr ? `: ${result.stderr.trim().slice(-400)}` : '.'}`)
        }

        return report
      } finally {
        checking = false
      }
    },

    install: () => runLong('install'),

    grant: () => runLong('grant'),

    onEvent: listener => {
      listeners.add(listener)

      return () => {
        listeners.delete(listener)
      }
    },

    stop(): void {
      stops++
      const child = runningChild
      runningChild = null

      if (child && child.exitCode === null) {
        deps.log('[toolhost] killing the running Computer Use install/grant')
        child.kill('SIGKILL')
      }
    }
  }
}
