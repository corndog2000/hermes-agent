import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import { EventEmitter } from 'node:events'
import { Readable } from 'node:stream'

import { describe, expect, it, vi } from 'vitest'

import { type BrowserDepsProgress, createBrowserDepsManager } from './browser-deps'
import type { ToolhostRuntime } from './toolhost-runtime'

const RUNTIME: ToolhostRuntime = {
  args: ['-m', 'toolhost'],
  command: '/venv/bin/python',
  env: { PYTHONPATH: '/repo/plugins/local-run:/repo' },
  label: 'checkout toolhost at /repo'
}

const REPORT = {
  chromium: null,
  estimated_bytes: 209_715_200,
  free_bytes: 500_000_000_000,
  harness: true,
  missing: ['chromium'],
  node: null,
  ready: false,
  store_root: '/repo/.store'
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
  const progress: BrowserDepsProgress[] = []

  const spawn = vi.fn((_command: string, _args: readonly string[], _options: SpawnOptions): ChildProcess => {
    if (overrides.spawnError) {
      throw overrides.spawnError
    }

    const child = makeChild()
    children.push(child)

    return child as unknown as ChildProcess
  })

  const manager = createBrowserDepsManager({
    env: {},
    log: message => logs.push(message),
    resolveRuntime: async () => (overrides.runtime === undefined ? RUNTIME : overrides.runtime),
    spawn
  })

  manager.onProgressChanged(event => progress.push(event))

  return { children, logs, manager, progress, spawn }
}

/** Let queued stdout 'data' handlers drain before the close event is observed. */
async function flush(): Promise<void> {
  await new Promise(resolve => setImmediate(resolve))
}

describe('browser-deps check', () => {
  it('spawns the toolhost deps check with the resolved runtime env', async () => {
    const h = harness()
    const pending = h.manager.check()
    await flush()
    h.children[0].writeStdout(`${JSON.stringify(REPORT)}\n`)
    h.children[0].close(0)
    await expect(pending).resolves.toEqual(REPORT)
    expect(h.spawn).toHaveBeenCalledWith('/venv/bin/python', ['-m', 'toolhost', 'deps', 'check'],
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

  it('rejects when the child never reports', async () => {
    const h = harness()
    const pending = h.manager.check()
    await flush()
    h.children[0].close(0) // exit 0, no stdout
    await expect(pending).rejects.toThrow(/dependency check failed/)
  })
})

describe('browser-deps install', () => {
  it('streams progress events and resolves with the final report', async () => {
    const h = harness()
    const pending = h.manager.install(false)
    await flush()
    h.children[0].writeStdout([
      '{"event":"start","package":"chromium"}',
      '{"event":"progress","package":"chromium","stage":"download","done":40,"total":100,"label":"chrome-win64.zip"}',
      '{"event":"done","package":"chromium"}',
      `{"event":"report","harness":true,"chromium":"C:/store/chrome.exe","node":null,"store_root":"/store","free_bytes":1,"estimated_bytes":2,"missing":[],"ready":true}`
    ].join('\n') + '\n')
    h.children[0].close(0)
    const report = await pending
    expect(report.ready).toBe(true)
    expect(report.chromium).toBe('C:/store/chrome.exe')
    expect(h.progress).toEqual([
      { done: 40, label: 'chrome-win64.zip', package: 'chromium', stage: 'download', total: 100 }
    ])
    expect(h.spawn).toHaveBeenCalledWith('/venv/bin/python', ['-m', 'toolhost', 'deps', 'install'], expect.anything())
  })

  it('passes --with-node when asked', async () => {
    const h = harness()
    const pending = h.manager.install(true)
    await flush()
    h.children[0].writeStdout('{"event":"report","harness":true,"chromium":"x","node":"y","store_root":null,"free_bytes":null,"estimated_bytes":0,"missing":[],"ready":true}\n')
    h.children[0].close(0)
    await expect(pending).resolves.toMatchObject({ ready: true })
    expect(h.spawn).toHaveBeenCalledWith(expect.any(String), ['-m', 'toolhost', 'deps', 'install', '--with-node'], expect.anything())
  })

  it('rejects with the install error event when the child fails', async () => {
    const h = harness()
    const pending = h.manager.install(false)
    await flush()
    h.children[0].writeStdout('{"event":"error","package":"chromium","error":"InstallError: download failed"}\n')
    h.children[0].close(1)
    await expect(pending).rejects.toThrow(/chromium: InstallError: download failed/)
  })

  it('a second concurrent install is refused', async () => {
    const h = harness()
    const first = h.manager.install(false)
    // No flush between the calls: a double click lands both before any await settles.
    await expect(h.manager.install(false)).rejects.toThrow(/already running/)
    await flush()
    expect(h.spawn).toHaveBeenCalledTimes(1)
    h.children[0].writeStdout('{"event":"report","harness":true,"chromium":"x","node":null,"store_root":null,"free_bytes":null,"estimated_bytes":0,"missing":[],"ready":true}\n')
    h.children[0].close(0)
    await expect(first).resolves.toBeTruthy()
  })

  it('stop() kills a live install child', async () => {
    const h = harness()
    const pending = h.manager.install(false)
    await flush()
    h.manager.stop()
    expect(h.children[0].kill).toHaveBeenCalledWith('SIGKILL')
    // The child closes non-zero after the kill; the promise rejects rather than hangs.
    h.children[0].close(null, 'SIGKILL')
    await expect(pending).rejects.toThrow()
  })

  it('stop() is a no-op between installs and allows the next one', async () => {
    const h = harness()
    h.manager.stop()
    const pending = h.manager.install(false)
    await flush()
    h.children[0].writeStdout('{"event":"report","harness":true,"chromium":"x","node":null,"store_root":null,"free_bytes":null,"estimated_bytes":0,"missing":[],"ready":true}\n')
    h.children[0].close(0)
    await expect(pending).resolves.toBeTruthy()
  })
})
