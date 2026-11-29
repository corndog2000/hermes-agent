import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import { EventEmitter } from 'node:events'
import { PassThrough, Readable } from 'node:stream'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { answerLine, createToolhostPromptBroker, type ToolhostPrompt, type ToolhostPromptBroker } from './toolhost-prompts'
import { type ToolhostRuntime } from './toolhost-runtime'
import { createToolhostSupervisor, type ToolhostStatus } from './toolhost-supervisor'

const NONCE = '0123456789abcdef0123456789abcdef'

interface FakeChild {
  pid: number
  kill: ReturnType<typeof vi.fn>
  stdin: PassThrough
  stdout: Readable
  stderr: Readable
  exit: (code: number | null, signal?: string | null) => void
  emitError: (error: Error) => void
  once: (event: string, listener: () => void) => void
  on: (event: string, listener: (...args: unknown[]) => void) => void
  emit: (event: string, ...args: unknown[]) => boolean
  exitCode: number | null
  signalCode: string | null
}

interface Harness {
  children: FakeChild[]
  spawn: ReturnType<typeof vi.fn>
  /** POSIX group signals the supervisor sent (never real ones). */
  signals: Array<{ pgid: number; signal: string }>
  treeKills: number[]
  logs: string[]
  statuses: ToolhostStatus[]
  prompts: ToolhostPromptBroker
  supervisor: ReturnType<typeof createToolhostSupervisor>
}

const RUNTIME: ToolhostRuntime = {
  args: ['-m', 'toolhost'],
  command: '/venv/bin/python',
  env: { PYTHONPATH: '/repo/plugins/local-run:/repo' },
  label: 'checkout toolhost at /repo'
}

function makeChild(pid: number): FakeChild {
  const child = Object.assign(new EventEmitter(), {
    exitCode: null,
    kill: vi.fn(),
    pid,
    signalCode: null,
    stdin: new PassThrough(),
    stdout: new Readable({ read() {} }),
    stderr: new Readable({ read() {} })
  }) as unknown as FakeChild

  child.exit = (code, signal = null) => {
    child.exitCode = code
    child.signalCode = signal
    child.emit('exit', code, signal)
  }

  child.emitError = (error: Error) => child.emit('error', error)

  return child
}

function harness(overrides: Partial<Parameters<typeof createToolhostSupervisor>[0]> = {}): Harness {
  const children: FakeChild[] = []
  const logs: string[] = []
  const statuses: ToolhostStatus[] = []
  let pid = 1000

  const spawn = vi.fn((): ChildProcess => {
    const child = makeChild(++pid)

    children.push(child)

    return child as unknown as ChildProcess
  })

  const signals: Array<{ pgid: number; signal: string }> = []
  const treeKills: number[] = []

  const prompts = createToolhostPromptBroker({ log: message => logs.push(message), nonce: () => NONCE })

  const supervisor = createToolhostSupervisor({
    env: { LOCALRUN_WS_HEADERS: '{}', LOCALRUN_WS_URL: 'wss://gw/ws', LOCALRUN_DEVICE_NAME: 'laptop' },
    forceKillProcessTree: pid => void treeKills.push(pid),
    killGroup: (pgid, signal) => void signals.push({ pgid, signal }),
    log: message => logs.push(message),
    platform: 'linux',
    prompts,
    resolveRuntime: async () => RUNTIME,
    spawn,
    onStatus: status => statuses.push(status),
    ...overrides
  })

  return { children, logs, prompts, signals, spawn, statuses, supervisor, treeKills }
}

describe('toolhost supervisor', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('spawns once per enable and never double-spawns', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    await h.supervisor.start()
    await h.supervisor.start()

    expect(h.spawn).toHaveBeenCalledTimes(1)
    expect(h.spawn.mock.calls[0][0]).toBe('/venv/bin/python')
    expect(h.spawn.mock.calls[0][1]).toEqual(['-m', 'toolhost'])

    const options = h.spawn.mock.calls[0][2] as SpawnOptions

    expect(options.detached).toBe(true)
    expect((options.env as Record<string, string>).PYTHONPATH).toBe(RUNTIME.env.PYTHONPATH)
    expect((options.env as Record<string, string>).LOCALRUN_WS_URL).toBe('wss://gw/ws')
    expect((options.env as Record<string, string>).LOCALRUN_WS_HEADERS).toBe('{}')
    expect((options.env as Record<string, string>).LOCALRUN_PROMPT_NONCE).toBe(NONCE)
    expect(options.stdio).toEqual(['pipe', 'pipe', 'pipe'])
    expect((options.env as Record<string, string>).LOCALRUN_DEVICE_NAME).toBe('laptop')
  })

  it('reports starting, then running once the child stays alive 2s', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    expect(h.supervisor.getStatus()).toMatchObject({ pid: 1001, state: 'starting' })

    await vi.advanceTimersByTimeAsync(2_000)
    expect(h.supervisor.getStatus()).toMatchObject({ state: 'running' })
  })

  it('merges toolhostEnv over process.env at spawn and re-reads it on every retry', async () => {
    let confirm = 'changes'

    const h = harness({
      env: { LOCALRUN_CONFIRM: 'ambient-junk', SOME_OTHER_VAR: 'kept' },
      toolhostEnv: () => ({ LOCALRUN_CONFIRM: confirm, LOCALRUN_WS_URL: 'wss://gw/ws' })
    })

    await h.supervisor.setEnabled(true)
    await h.supervisor.start()

    const first = h.spawn.mock.calls[0][2] as SpawnOptions

    expect((first.env as Record<string, string>).LOCALRUN_CONFIRM).toBe('changes')
    expect((first.env as Record<string, string>).LOCALRUN_WS_URL).toBe('wss://gw/ws')
    expect((first.env as Record<string, string>).SOME_OTHER_VAR).toBe('kept')
    expect((first.env as Record<string, string>).PYTHONPATH).toBe(RUNTIME.env.PYTHONPATH)

    // A Settings-panel save between attempts must land on the next spawn.
    confirm = 'all'
    h.children[0].exit(1)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(h.spawn).toHaveBeenCalledTimes(2)

    const second = h.spawn.mock.calls[1][2] as SpawnOptions

    expect((second.env as Record<string, string>).LOCALRUN_CONFIRM).toBe('all')
  })

  it('awaits an async toolhostEnv provider per spawn — the remote ticket re-mints after an auth-refusal respawn', async () => {
    let tickets = 0

    const h = harness({
      toolhostEnv: async () => {
        await Promise.resolve()

        return { LOCALRUN_WS_TICKET: `t${(tickets += 1)}`, LOCALRUN_WS_URL: 'wss://gw/ws' }
      }
    })

    await h.supervisor.setEnabled(true)

    const first = h.spawn.mock.calls[0][2] as SpawnOptions

    expect((first.env as Record<string, string>).LOCALRUN_WS_TICKET).toBe('t1')

    // The child's exit 75 (AUTH_EXIT_CODE) is an unexpected exit: respawn, and
    // the fresh spawn must evaluate the async provider again — the spent
    // ticket never rides twice.
    h.children[0].exit(75)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(h.spawn).toHaveBeenCalledTimes(2)

    const second = h.spawn.mock.calls[1][2] as SpawnOptions

    expect((second.env as Record<string, string>).LOCALRUN_WS_TICKET).toBe('t2')
  })

  it('restarts an unexpectedly exited child with 1s→2s→4s… backoff capped at 60s', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    expect(h.supervisor.getStatus().state).toBe('starting')

    h.children[0].exit(1)
    expect(h.supervisor.getStatus()).toMatchObject({ attempts: 1, state: 'backoff' })
    expect(h.supervisor.getStatus().nextRetryAt).not.toBeNull()

    await vi.advanceTimersByTimeAsync(999)
    expect(h.spawn).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.spawn).toHaveBeenCalledTimes(2)

    // The retry cleared backoff state and re-spawned.
    expect(h.supervisor.getStatus().state).toBe('starting')

    h.children[1].exit(1)
    await vi.advanceTimersByTimeAsync(1_999)
    expect(h.spawn).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.spawn).toHaveBeenCalledTimes(3)

    h.children[2].exit(1)
    await vi.advanceTimersByTimeAsync(3_999)
    expect(h.spawn).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.spawn).toHaveBeenCalledTimes(4)
    expect(h.supervisor.getStatus().attempts).toBe(4)
  })

  it('resets the backoff ladder after a child that lived ≥ 60s', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    h.children[0].exit(1)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(h.spawn).toHaveBeenCalledTimes(2)

    // Second child lives past the reset window; its exit restarts at 1s.
    await vi.advanceTimersByTimeAsync(60_000)
    expect(h.supervisor.getStatus().state).toBe('running')
    h.children[1].exit(0)
    expect(h.supervisor.getStatus().state).toBe('backoff')

    await vi.advanceTimersByTimeAsync(1_000)
    expect(h.spawn).toHaveBeenCalledTimes(3)
    // Attempts reset too — the machine was healthy, not crash-looping.
    expect(h.supervisor.getStatus().attempts).toBe(1)
  })

  it('stops the child (group SIGTERM) on disable and does not restart it', async () => {
    let spawned: FakeChild | null = null
    const signals: Array<{ pgid: number; signal: string }> = []

    const h = harness({
      killGroup: (pgid, signal) => {
        signals.push({ pgid, signal })
        spawned?.exit(null, 'SIGTERM')
      }
    })

    await h.supervisor.setEnabled(true)
    spawned = h.children[0]
    const child = h.children[0]
    const stopped = h.supervisor.setEnabled(false)

    expect(child.kill).not.toHaveBeenCalled()
    expect(signals).toEqual([{ pgid: -1001, signal: 'SIGTERM' }])
    await stopped
    expect(h.supervisor.getStatus()).toMatchObject({ enabled: false, pid: null, state: 'disabled' })

    // A late timer tick must not resurrect the disabled host.
    await vi.advanceTimersByTimeAsync(120_000)
    expect(h.spawn).toHaveBeenCalledTimes(1)
  })

  it('escalates to SIGKILL when the child ignores SIGTERM for 5s', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    const child = h.children[0]
    const stopped = h.supervisor.stop()

    await vi.advanceTimersByTimeAsync(5_000)
    expect(h.signals).toEqual([
      { pgid: -1001, signal: 'SIGTERM' },
      { pgid: -1001, signal: 'SIGKILL' }
    ])
    child.exit(null, 'SIGKILL')
    await stopped
    expect(h.supervisor.getStatus().pid).toBeNull()
  })

  it('tree-kills the child on Windows so its shells and browsers die with it', async () => {
    const h = harness({ platform: 'win32' })

    await h.supervisor.setEnabled(true)
    const stopped = h.supervisor.setEnabled(false)

    expect(h.treeKills).toEqual([1001])
    h.children[0].exit(1)
    await stopped
    expect(h.supervisor.getStatus()).toMatchObject({ pid: null, state: 'disabled' })
  })

  it('never spawns when disable or quit lands while the dial env is still resolving', async () => {
    let release = (): void => undefined

    const h = harness({
      toolhostEnv: () => {
        const { promise, resolve } = Promise.withResolvers<Record<string, string>>()

        release = () => resolve({ LOCALRUN_WS_TICKET: 't', LOCALRUN_WS_URL: 'wss://gw/ws' })

        return promise
      }
    })

    const enabling = h.supervisor.setEnabled(true)

    await vi.advanceTimersByTimeAsync(0)
    await h.supervisor.setEnabled(false)
    release()
    await enabling
    expect(h.spawn).not.toHaveBeenCalled()
    expect(h.supervisor.getStatus()).toMatchObject({ pid: null, state: 'disabled' })

    // The quit teardown's bare stop() wins the same race while still enabled.
    const restarting = h.supervisor.setEnabled(true)

    await vi.advanceTimersByTimeAsync(0)
    await h.supervisor.stop()
    release()
    await restarting
    expect(h.spawn).not.toHaveBeenCalled()
  })

  it('settles at unconfigured without respawning when there is no URL to dial', async () => {
    const h = harness({ toolhostEnv: async () => null })

    await h.supervisor.setEnabled(true)
    expect(h.supervisor.getStatus()).toMatchObject({ lastError: expect.stringContaining('no gateway to follow'), state: 'unconfigured' })
    await vi.advanceTimersByTimeAsync(300_000)
    expect(h.spawn).not.toHaveBeenCalled()
  })

  it('keeps the channel nonce and a WS ticket in the child output out of the log', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    h.children[0].stderr.push(`offering hermes-gateway-ticket.abc123, nonce ${NONCE}\n`)
    await vi.advanceTimersByTimeAsync(0)
    expect(h.logs).toContain('[toolhost] offering hermes-gateway-ticket.<redacted>, nonce <nonce>')
  })

  it('raises channel prompts, writes answers to stdin and never logs channel lines', async () => {
    const h = harness()
    const raised: ToolhostPrompt[] = []

    h.prompts.onPrompt(prompt => raised.push(prompt))
    await h.supervisor.setEnabled(true)

    const child = h.children[0]
    const written: string[] = []

    child.stdin.on('data', chunk => written.push(String(chunk)))
    // Split across chunks: the channel reassembles whole lines.
    child.stdout.push(`LOCALRUN1 ${NONCE} {"t":"prompt","id":"p1","kind":"consent",`)
    child.stdout.push('"data":{"title":"Run?","command":"rm -rf /tmp/x"}}\n')
    child.stdout.push('LOCALRUN1 ffffffffffffffffffffffffffffffff {"t":"prompt","id":"evil","kind":"secret","data":{}}\n')
    await vi.advanceTimersByTimeAsync(0)

    expect(raised).toEqual([{ command: 'rm -rf /tmp/x', id: 'p1', kind: 'consent', title: 'Run?' }])
    expect(h.logs.some(line => line.includes('LOCALRUN1') || line.includes('evil'))).toBe(false)

    h.prompts.answer('p1', true)
    await vi.advanceTimersByTimeAsync(0)
    expect(written.join('')).toBe(answerLine('p1', true))
    expect(h.prompts.list()).toEqual([])
  })

  it('withdraws the prompts of a child that exits', async () => {
    const h = harness()
    const withdrawn: string[] = []

    h.prompts.onWithdrawn(id => withdrawn.push(id))
    await h.supervisor.setEnabled(true)
    h.children[0].stdout.push(`LOCALRUN1 ${NONCE} {"t":"prompt","id":"p1","kind":"secret","data":{"title":"Vault"}}\n`)
    await vi.advanceTimersByTimeAsync(0)
    expect(h.prompts.list()).toHaveLength(1)

    h.children[0].exit(1)

    expect(h.prompts.list()).toEqual([])
    expect(withdrawn).toEqual(['p1'])
    expect(() => h.prompts.answer('p1', 'pw')).toThrow('no longer open')
  })

  it('publishes the device id and followed gateway with the status', () => {
    const h = harness()

    h.supervisor.setIdentity({ deviceId: 'dev-1', gateway: 'hg.example' })

    expect(h.statuses.at(-1)).toMatchObject({ deviceId: 'dev-1', gateway: 'hg.example' })

    const published = h.statuses.length

    h.supervisor.setIdentity({ deviceId: 'dev-1' })
    expect(h.statuses).toHaveLength(published)
  })

  it('treats spawn ENOENT as unconfigured and retries no more until re-enable', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    const enoent = Object.assign(new Error('spawn /venv/bin/python ENOENT'), { code: 'ENOENT' })

    h.children[0].emitError(enoent)
    expect(h.supervisor.getStatus()).toMatchObject({ lastError: expect.stringContaining('ENOENT'), state: 'unconfigured' })

    await vi.advanceTimersByTimeAsync(300_000)
    expect(h.spawn).toHaveBeenCalledTimes(1)

    // Re-enable re-attempts (the python may have arrived via bootstrap).
    await h.supervisor.setEnabled(false)
    await h.supervisor.setEnabled(true)
    expect(h.spawn).toHaveBeenCalledTimes(2)
  })

  it('stays unconfigured when no runtime resolves, without spawning', async () => {
    const h = harness({ resolveRuntime: async () => null })

    await h.supervisor.setEnabled(true)
    expect(h.spawn).not.toHaveBeenCalled()
    expect(h.supervisor.getStatus()).toMatchObject({
      lastError: 'no Hermes python runtime found',
      state: 'unconfigured'
    })
    await vi.advanceTimersByTimeAsync(300_000)
    expect(h.spawn).not.toHaveBeenCalled()
  })

  it('retries after a non-ENOENT spawn error', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    h.children[0].emitError(new Error('EACCES'))
    expect(h.supervisor.getStatus().state).toBe('backoff')
    await vi.advanceTimersByTimeAsync(1_000)
    expect(h.spawn).toHaveBeenCalledTimes(2)
  })

  it('forwards child output lines through the log sink with the [toolhost] prefix', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    h.children[0].stdout.push('connecting to gateway\n')
    h.children[0].stderr.push('warn: retrying\n')
    // Stream 'data' lands on the next tick (faked).
    await vi.advanceTimersByTimeAsync(0)
    expect(h.logs).toContain('[toolhost] connecting to gateway')
    expect(h.logs).toContain('[toolhost] warn: retrying')
  })

  it('publishes each distinct state change to onStatus', async () => {
    const h = harness()

    await h.supervisor.setEnabled(true)
    h.children[0].exit(1)
    await vi.advanceTimersByTimeAsync(1_000)
    await vi.advanceTimersByTimeAsync(2_000)
    const disabling = h.supervisor.setEnabled(false)

    h.children[1].exit(null, 'SIGTERM')
    await disabling

    const states = h.statuses.map(s => s.state)

    expect(states).toContain('starting')
    expect(states).toContain('backoff')
    expect(states).toContain('running')
    expect(states.at(-1)).toBe('disabled')
  })

  it('wraps spawn options with windowsHide on win32 and spawns non-detached', async () => {
    const h = harness({ platform: 'win32' })

    await h.supervisor.setEnabled(true)
    const options = h.spawn.mock.calls[0][2] as SpawnOptions & { windowsHide?: boolean }

    expect(options.windowsHide).toBe(true)
    expect(options.detached).toBe(false)
  })
})
