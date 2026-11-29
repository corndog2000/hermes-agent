/**
 * browser-deps.ts
 *
 * The Browser-Automation onboarding probe (P4): asks the machine's Hermes python
 * (`python -m toolhost deps check|install`) what `browser_exec` still needs — the
 * browser-harness engine (a core dependency), a PM Chromium, optionally Node — and
 * streams the install's JSONL progress to the renderer. Electron never talks to pm
 * itself; the ToolHost CLI answers in the same runtime the ToolHost child will run
 * browser_exec in, so "ready" here means ready for real.
 *
 * Dependency-free (no electron import), injectable spawn + runtime resolver, same
 * shape as toolhost-supervisor.ts.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'

import type { ToolhostRuntime } from './toolhost-runtime'
import { hiddenWindowsChildOptions } from './windows-child-options'

/** The JSON `toolhost deps check` prints (mirrors toolhost/browser_deps.check_report). */
export interface BrowserDepsReport {
  harness: boolean
  chromium: string | null
  node: string | null
  store_root: string | null
  free_bytes: number | null
  estimated_bytes: number
  missing: string[]
  ready: boolean
}

export interface BrowserDepsProgress {
  package: string
  stage: string
  done: number
  total: number
  label: string
}

export interface BrowserDepsDeps {
  resolveRuntime: () => Promise<ToolhostRuntime | null>
  spawn: (command: string, args: readonly string[], options: SpawnOptions) => ChildProcess
  env: NodeJS.ProcessEnv
  log: (message: string) => void
  checkTimeoutMs?: number
}

export interface BrowserDepsManager {
  check(): Promise<BrowserDepsReport>
  install(withNode: boolean): Promise<BrowserDepsReport>
  /** Subscribe to install progress (renderer broadcast); returns the unsubscribe. */
  onProgressChanged: (listener: (progress: BrowserDepsProgress) => void) => () => void
  /** Kill a running install (app teardown); a no-op otherwise. */
  stop(): void
}

const DEFAULT_CHECK_TIMEOUT_MS = 60_000
const STDERR_TAIL_CHARS = 2000

interface RunResult {
  code: number | null
  stdout: string
  stderr: string
}

function parseReport(raw: string): BrowserDepsReport | null {
  try {
    const value = JSON.parse(raw) as Partial<BrowserDepsReport>

    if (typeof value.harness === 'boolean' && Array.isArray(value.missing) && typeof value.ready === 'boolean') {
      return value as BrowserDepsReport
    }
  } catch {
    // fall through
  }

  return null
}

export function createBrowserDepsManager(deps: BrowserDepsDeps): BrowserDepsManager {
  const checkTimeoutMs = deps.checkTimeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS
  const listeners = new Set<(progress: BrowserDepsProgress) => void>()
  let installChild: ChildProcess | null = null
  let installing = false
  let checking = false
  /** Bumped by stop(): a run still resolving its runtime must not spawn after. */
  let stops = 0

  const emitProgress = (progress: BrowserDepsProgress): void => {
    for (const listener of listeners) {
      listener(progress)
    }
  }

  async function spawnDeps(argv: string[], onEvent?: (event: Record<string, unknown>) => void): Promise<RunResult> {
    const stopsBefore = stops
    const runtime = await deps.resolveRuntime()

    if (stops !== stopsBefore) {
      throw new Error('The dependency probe was stopped.')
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
      reject(new Error(`Could not launch the dependency probe (${runtime.command}): ${error instanceof Error ? error.message : String(error)}`))

      return promise
    }

    let stdout = ''
    let stderr = ''
    let lineRemainder = ''
    const subcommand = argv[1]

    // Only `check` gets a deadline; an install runs until it ends or the app stops it.
    const timer = subcommand === 'check'
      ? setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('The dependency check timed out after 60s.'))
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
      reject(new Error(`The dependency probe failed to start: ${error.message}`))
    })
    child.on('close', code => {
      clearTimeout(timer)

      if (installChild === child) {
        installChild = null
      }

      // First settle wins (a timeout reject already closed this promise).
      resolve({ code, stderr: stderr.slice(-STDERR_TAIL_CHARS), stdout })
    })

    if (subcommand === 'install') {
      installChild = child
    }

    return await promise
  }

  return {
    async check(): Promise<BrowserDepsReport> {
      if (checking) {
        throw new Error('A dependency check is already running.')
      }

      checking = true

      try {
        const result = await spawnDeps(['deps', 'check'])
        const report = parseReport(result.stdout.trim())

        if (!report) {
          deps.log(`[toolhost] deps check unparseable (code ${result.code}): ${result.stderr}`)
          throw new Error(`The dependency check failed${result.stderr ? `: ${result.stderr.trim().slice(-400)}` : '.'}`)
        }

        return report
      } finally {
        checking = false
      }
    },

    async install(withNode: boolean): Promise<BrowserDepsReport> {
      // Set before the first await: two back-to-back calls (double click, two
      // windows) must not both reach the spawn.
      if (installing) {
        throw new Error('A browser dependency install is already running.')
      }

      installing = true

      try {
        const argv = withNode ? ['deps', 'install', '--with-node'] : ['deps', 'install']
        const outcome: { error?: string; report?: BrowserDepsReport } = {}

        const result = await spawnDeps(argv, event => {
          // Live JSONL events: progress streams to the renderer as the child prints.
          if (event.event === 'progress') {
            emitProgress({
              package: String(event.package ?? ''),
              stage: String(event.stage ?? ''),
              done: Number(event.done ?? 0),
              total: Number(event.total ?? 0),
              label: String(event.label ?? '')
            })
          } else if (event.event === 'error') {
            outcome.error = `${event.package}: ${event.error}`
          } else if (event.event === 'report') {
            outcome.report = event as unknown as BrowserDepsReport
          }
        })

        if (result.code !== 0 || !outcome.report) {
          const detail = outcome.error ?? result.stderr.trim().slice(-400)
          deps.log(`[toolhost] deps install failed (code ${result.code}): ${detail}`)
          throw new Error(detail || `The installer exited with code ${result.code ?? 'unknown'}.`)
        }

        return outcome.report
      } finally {
        installing = false
      }
    },

    onProgressChanged: listener => {
      listeners.add(listener)

      return () => {
        listeners.delete(listener)
      }
    },

    stop(): void {
      stops++
      const child = installChild
      installChild = null

      if (child && child.exitCode === null) {
        deps.log('[toolhost] killing the running browser dependency install')
        child.kill('SIGKILL')
      }
    }
  }
}
