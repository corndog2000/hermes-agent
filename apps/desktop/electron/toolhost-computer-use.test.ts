import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import { EventEmitter } from 'node:events'
import { Readable } from 'node:stream'

import { describe, expect, it, vi } from 'vitest'

import { type ComputerUseEvent, createComputerUseManager } from './toolhost-computer-use'
import type { ToolhostRuntime } from './toolhost-runtime'

const RUNTIME: ToolhostRuntime = {
  args: ['-m', 'toolhost'],
  command: '/venv/bin/python',
  env: { PYTHONPATH: '/repo/plugins/local-run:/repo' },
  label: 'checkout toolhost at /repo'
}

function report(over: Record<string, unknown> = {}) {
  return {
    accessibility: null,
    backend: 'cua',
    can_grant: false,
    checks: [],
    display_server: null,
    estimated_bytes: 157_286_400,
    error: null,
    free_bytes: 500_000_000_000,
    installed: true,
    missing: [],
    native_wayland: false,
    platform: 'win32',
    platform_supported: true,
    ready: true,
    screen_recording: null,
    store_root: 'C:/store',
    version: 'cua-driver 0.21.0',
    warnings: [],
    ...over
  }
}

interface FakeChild {
  kill: ReturnType<typeof vi.fn>
  stdout: Readable
  stderr: Readable
  close: (code: number | null, signal?: string | null) => void
  writeStdout: (chunk: string) => void
  writeStderr: (chunk: string) => void
  emitError: (error: Error) => void
  exitCode: number | null
  signalCode: string | null
  emit: (event: string, ...args: unknown[]) => boolean
  on: (event: string, listener: (...args: unknown[]) => void) => void
}

function makeChild(): FakeChild {
  const child = Object.assign(new EventEmitter(), {
    exitCode: null,
    kill: vi.fn(),
    signalCode: null,
    stdout: new Readable({ read() {} }),
    stderr: new Readable({ read() {} })
  }) as unknown as FakeChild

  child.close = (code, signal = null) => {
    child.exitCode = code
    child.signalCode = signal
    child.emit('close', code, signal)
  }

  child.writeStdout = (chunk: string) => child.stdout.push(chunk)
  child.writeStderr = (chunk: string) => child.stderr.push(chunk)
  child.emitError = (error: Error) => child.emit('error', error)

  return child
}

function harness(overrides: {
  runtime?: ToolhostRuntime | null
  spawnError?: Error
} = {}) {
  const children: FakeChild[] = []
  const logs: string[] = []
  const events: ComputerUseEvent[] = []

  const spawn = vi.fn((_command: string, _args: readonly string[], _options: SpawnOptions): ChildProcess => {
    if (overrides.spawnError) {
      throw overrides.spawnError
    }

    const child = makeChild()
    children.push(child)

    return child as unknown as ChildProcess
  })

  const manager = createComputerUseManager({
    env: {},
    log: message => logs.push(message),
    resolveRuntime: async () => (overrides.runtime === undefined ? RUNTIME : overrides.runtime),
    spawn
  })

  manager.onEvent(event => events.push(event))

  return { children, events, logs, manager, spawn }
}

/** Let queued stdout 'data' handlers drain before the close event is observed. */
async function flush(): Promise<void> {
  await new Promise(resolve => setImmediate(resolve))
}

describe('computer-use check', () => {
  it('spawns the toolhost computer-use check with the resolved runtime env', async () => {
    const h = harness()
    const pending = h.manager.check()
    await flush()
    h.children[0].writeStdout(`${JSON.stringify(report())}\n`)
    h.children[0].close(0)
    await expect(pending).resolves.toEqual(report())
    expect(h.spawn).toHaveBeenCalledWith('/venv/bin/python', ['-m', 'toolhost', 'computer-use', 'check'],
      expect.objectContaining({
        env: expect.objectContaining({ PYTHONPATH: '/repo/plugins/local-run:/repo' })
      }))
  })

  it('rejects without a runtime and never spawns', async () => {
    const h = harness({ runtime: null })
    await expect(h.manager.check()).rejects.toThrow(/No Hermes Python runtime/)
    expect(h.spawn).not.toHaveBeenCalled()
  })

  it('rejects with the child stderr when the report is missing', async () => {
    const h = harness()
    const pending = h.manager.check()
    await flush()
    h.children[0].writeStderr('ModuleNotFoundError: pm')
    h.children[0].close(1)
    await expect(pending).rejects.toThrow(/ModuleNotFoundError/)
  })

  it('rejects on spawn error', async () => {
    const h = harness({ spawnError: new Error('ENOENT') })
    await expect(h.manager.check()).rejects.toThrow(/ENOENT/)
  })

  it('passes a Wayland warning through untouched', async () => {
    const h = harness()
    const pending = h.manager.check()
    await flush()
    h.children[0].writeStdout(`${JSON.stringify(report({
      display_server: 'wayland',
      platform: 'linux',
      warnings: ['wayland_x11_recommended']
    }))}\n`)
    h.children[0].close(0)
    const value = await pending
    expect(value.warnings).toEqual(['wayland_x11_recommended'])
    expect(value.display_server).toBe('wayland')
  })
})

describe('computer-use install', () => {
  it('streams progress events and resolves with the final report', async () => {
    const h = harness()
    const pending = h.manager.install()
    await flush()
    h.children[0].writeStdout([
      '{"event":"start","package":"cua-driver"}',
      '{"event":"progress","package":"cua-driver","stage":"download","done":40,"total":100,"label":"cua-driver-rs.tar.gz"}',
      '{"event":"done","package":"cua-driver"}',
      `{"event":"report",${Object.entries(report({ installed: true, missing: [] }))
        .map(([key, value]) => `"${key}":${JSON.stringify(value)}`).join(',')}}`
    ].join('\n') + '\n')
    h.children[0].close(0)
    const value = await pending
    expect(value.installed).toBe(true)
    expect(h.events).toEqual([
      { done: 40, kind: 'progress', label: 'cua-driver-rs.tar.gz', package: 'cua-driver', stage: 'download', total: 100 }
    ])
    expect(h.spawn).toHaveBeenCalledWith('/venv/bin/python', ['-m', 'toolhost', 'computer-use', 'install'], expect.anything())
  })

  it('rejects with the install error event when the child fails', async () => {
    const h = harness()
    const pending = h.manager.install()
    await flush()
    h.children[0].writeStdout('{"event":"error","package":"cua-driver","error":"InstallError: download failed"}\n')
    h.children[0].close(1)
    await expect(pending).rejects.toThrow(/InstallError: download failed/)
  })

  it('a second concurrent install is refused', async () => {
    const h = harness()
    const first = h.manager.install()
    // No flush between the calls: a double click lands both before any await settles.
    await expect(h.manager.grant()).rejects.toThrow(/already running/)
    await flush()
    expect(h.spawn).toHaveBeenCalledTimes(1)
    h.children[0].writeStdout(`${JSON.stringify({ event: 'report', ...report() })}\n`)
    h.children[0].close(0)
    await expect(first).resolves.toMatchObject({ installed: true })
  })

  it('stop() kills a live install child', async () => {
    const h = harness()
    const pending = h.manager.install()
    await flush()
    h.manager.stop()
    expect(h.children[0].kill).toHaveBeenCalledWith('SIGKILL')
    h.children[0].close(null, 'SIGKILL')
    await expect(pending).rejects.toThrow()
  })
})

describe('computer-use grant', () => {
  it('streams the driver output lines and resolves with the refreshed report', async () => {
    const h = harness()
    const pending = h.manager.grant()
    await flush()
    h.children[0].writeStdout([
      '{"event":"grant_line","line":"Open System Settings > Privacy & Security"}',
      `{"event":"report",${Object.entries(report({
        accessibility: true,
        can_grant: true,
        platform: 'darwin',
        ready: true,
        screen_recording: true
      })).map(([key, value]) => `"${key}":${JSON.stringify(value)}`).join(',')}}`
    ].join('\n') + '\n')
    h.children[0].close(0)
    const value = await pending
    expect(value.accessibility).toBe(true)
    expect(h.events).toEqual([{ kind: 'grant_line', line: 'Open System Settings > Privacy & Security' }])
    expect(h.spawn).toHaveBeenCalledWith('/venv/bin/python', ['-m', 'toolhost', 'computer-use', 'grant'], expect.anything())
  })

  it('resolves with the report even on a non-zero exit (grant declined)', async () => {
    const h = harness()
    const pending = h.manager.grant()
    await flush()
    h.children[0].writeStdout(`${JSON.stringify({
      event: 'report',
      ...report({ accessibility: false, can_grant: true, platform: 'darwin', ready: false })
    })}\n`)
    h.children[0].close(1)
    await expect(pending).resolves.toMatchObject({ accessibility: false, ready: false })
  })

  it('rejects with the error event off macOS', async () => {
    const h = harness()
    const pending = h.manager.grant()
    await flush()
    h.children[0].writeStdout('{"event":"error","error":"Computer Use permissions are a macOS concept; nothing to grant here."}\n')
    h.children[0].close(64)
    await expect(pending).rejects.toThrow(/macOS concept/)
  })

  it('stop() kills a live grant child', async () => {
    const h = harness()
    const pending = h.manager.grant()
    await flush()
    h.manager.stop()
    expect(h.children[0].kill).toHaveBeenCalledWith('SIGKILL')
    h.children[0].close(null, 'SIGKILL')
    await expect(pending).rejects.toThrow()
  })
})
