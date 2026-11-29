/**
 * toolhost-boot.test.ts
 *
 * The wiring main.ts hands to toolhost-boot.ts, minus a live Electron: the
 * machine's ui-preferences store is the config's home, the LOCALRUN_* bridge
 * values are derived per spawn from the followed connection and handed to the
 * ToolHost child alone, the child runs under main's backend env contract with
 * the app's HERMES_HOME, and the boot step starts the child only when the
 * persisted toggle says so.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import { EventEmitter } from 'node:events'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { hostname, tmpdir } from 'node:os'
import { join } from 'node:path'

import { afterEach, describe, expect, it, vi } from 'vitest'

import { createToolhostBoot, type ToolhostBoot } from './toolhost-boot'
import { type ToolhostConfigPatch, writeToolhostConfig } from './toolhost-config'
import type { ToolhostDial } from './toolhost-dial'
import { uiPreferencesPath, uiPreferencesRoot } from './ui-preferences'

vi.mock('electron', () => ({
  // The supervisor broadcasts every state change to the windows; this probe has none.
  BrowserWindow: { getAllWindows: () => [] }
}))

const tempHomes: string[] = []

const REMOTE_DIAL: ToolhostDial = {
  gateway: 'hg.example',
  headers: { Cookie: 's=1' },
  ticket: '',
  url: 'wss://hg.example/api/plugins/local-run/ws'
}

interface Harness {
  boot: ToolhostBoot
  channels: string[]
  env: NodeJS.ProcessEnv
  hermesHome: string
  logs: string[]
  persist: (patch: ToolhostConfigPatch) => Promise<unknown>
  spawn: ReturnType<typeof vi.fn>
}

interface HarnessOptions {
  deviceId?: string
  env?: NodeJS.ProcessEnv
  resolveDial?: () => Promise<ToolhostDial | null>
  runtime?: boolean
}

/** main's contribution in one call: a temp HERMES_HOME/userData and fake machine facts. */
function harness(options: HarnessOptions = {}): Harness {
  const hermesHome = mkdtempSync(join(tmpdir(), 'toolhost-boot-'))

  tempHomes.push(hermesHome)

  if (options.runtime) {
    // A source checkout the runtime ladder accepts as the dev rung.
    mkdirSync(join(hermesHome, 'checkout', 'hermes_cli'), { recursive: true })
    writeFileSync(join(hermesHome, 'checkout', 'hermes_cli', 'main.py'), '')
  }

  if (options.deviceId) {
    mkdirSync(join(hermesHome, 'local-run'), { recursive: true })
    writeFileSync(join(hermesHome, 'local-run', 'device_id'), `${options.deviceId}\n`)
  }

  const channels: string[] = []

  const env: NodeJS.ProcessEnv = {
    ...options.env,
    // A real file as the developer python override: the runtime ladder resolves
    // only when the test asks for a runtime (isSourceRoot below).
    HERMES_DESKTOP_PYTHON: process.execPath
  }

  const logs: string[] = []

  const spawn = vi.fn((_command: string, _args: readonly string[], _options: SpawnOptions): ChildProcess => {
    return Object.assign(new EventEmitter(), { exitCode: null, pid: 4242, signalCode: null }) as unknown as ChildProcess
  })

  const store = { preferencesFile: uiPreferencesPath(uiPreferencesRoot(hermesHome)) }

  const boot = createToolhostBoot({
    activeHermesRoot: join(hermesHome, 'hermes-agent'),
    env,
    forceKillProcessTree: () => undefined,
    hermesHome,
    ipcMain: { handle: (channel: string) => void channels.push(channel) },
    isPackaged: false,
    isSourceRoot: () => options.runtime === true,
    log: message => logs.push(message),
    ownershipFile: join(hermesHome, 'toolhost-ownership.json'),
    processStartMarker: async pid => `test:${pid}`,
    rendererUrl: () => 'file:///app/index.html',
    resolveDial: options.resolveDial ?? (async () => null),
    sourceRepoRoot: join(hermesHome, 'checkout'),
    spawn
  })

  return { boot, channels, env, hermesHome, logs, persist: patch => writeToolhostConfig(store, patch), spawn }
}

afterEach(() => {
  for (const dir of tempHomes.splice(0)) {
    rmSync(dir, { force: true, recursive: true })
  }
})

describe('createToolhostBoot', () => {
  it('hands the child the followed dial and the confirm policy, never via process.env', async () => {
    const { boot, env, persist } = harness({ resolveDial: async () => REMOTE_DIAL })

    await persist({ confirm: 'all', enabled: true })

    expect(await boot.toolhostEnv()).toEqual({
      LOCALRUN_CONFIRM: 'all',
      LOCALRUN_DEVICE_NAME: hostname(),
      LOCALRUN_WS_HEADERS: '{"Cookie":"s=1"}',
      LOCALRUN_WS_URL: 'wss://hg.example/api/plugins/local-run/ws'
    })
    expect(env.LOCALRUN_WS_URL).toBeUndefined()
    expect(env.LOCALRUN_CONFIRM).toBeUndefined()
    expect(boot.supervisor.getStatus().gateway).toBe('hg.example')
  })

  it('defaults the confirm policy to changes', async () => {
    const { boot } = harness({ resolveDial: async () => REMOTE_DIAL })

    expect((await boot.toolhostEnv())?.LOCALRUN_CONFIRM).toBe('changes')
  })

  it('derives the dial per spawn — a remote ticket is minted fresh each time and rides apart from the URL', async () => {
    let mints = 0

    const { boot } = harness({ resolveDial: async () => ({ ...REMOTE_DIAL, ticket: `t${(mints += 1)}` }) })

    const first = await boot.toolhostEnv()
    const second = await boot.toolhostEnv()

    expect(first?.LOCALRUN_WS_TICKET).toBe('t1')
    expect(second?.LOCALRUN_WS_TICKET).toBe('t2')
    expect(second?.LOCALRUN_WS_URL).not.toContain('ticket')
  })

  it('reports nowhere to dial when there is no connection to follow', async () => {
    const { boot } = harness()

    expect(await boot.toolhostEnv()).toBeNull()
    expect(boot.supervisor.getStatus().gateway).toBeNull()
  })

  it('settles unconfigured, never spawning, when the followed gateway is refused', async () => {
    const { boot, persist, spawn } = harness({
      resolveDial: async () => {
        throw new Error('refusing to dial hg.example over http: a remote gateway needs https')
      },
      runtime: true
    })

    await persist({ enabled: true })
    boot.startIfPersistedEnabled()

    await vi.waitFor(() => expect(boot.supervisor.getStatus().state).toBe('unconfigured'))
    expect(boot.supervisor.getStatus().lastError).toContain('needs https')
    expect(spawn).not.toHaveBeenCalled()
  })

  it('spawns the child under the backend env contract with the app HERMES_HOME', async () => {
    const { boot, hermesHome, persist, spawn } = harness({
      env: { PYTHONHOME: '/stale/python' },
      resolveDial: async () => REMOTE_DIAL,
      runtime: true
    })

    await persist({ enabled: true })
    boot.startIfPersistedEnabled()

    await vi.waitFor(() => expect(spawn).toHaveBeenCalledTimes(1))

    const env = (spawn.mock.calls[0][2] as SpawnOptions).env as Record<string, string>

    // Desktop reads <HERMES_HOME>/local-run/device_id; the child must persist it there.
    expect(env.HERMES_HOME).toBe(hermesHome)
    expect(env.PYTHONHOME).toBe('')
    expect(env.PYTHONUTF8).toBe('1')
    expect(env.LOCALRUN_WS_URL).toBe(REMOTE_DIAL.url)
    expect(env.LOCALRUN_PROMPT_NONCE).toMatch(/^[0-9a-f]{32}$/)
    // Exit before disabling, so the stop never signals a real process group.
    const child: EventEmitter = spawn.mock.results[0].value

    child.emit('exit', 0, null)
    await boot.supervisor.setEnabled(false)
  })

  it('publishes the persisted device id with the status', async () => {
    const { boot } = harness({ deviceId: 'dev-laptop' })

    await vi.waitFor(() => expect(boot.supervisor.getStatus().deviceId).toBe('dev-laptop'))
  })

  it('registers the settings and prompt IPC on the injected ipcMain', () => {
    const { channels } = harness()

    expect(channels).toEqual(
      expect.arrayContaining([
        'hermes:toolhost:answer-prompt',
        'hermes:toolhost:get-config',
        'hermes:toolhost:get-device-id',
        'hermes:toolhost:get-prompts',
        'hermes:toolhost:get-status',
        'hermes:toolhost:set-config',
        'hermes:toolhost:set-enabled'
      ])
    )
  })

  it('starts nothing while the persisted toggle is off', () => {
    const { boot, logs, spawn } = harness()

    boot.startIfPersistedEnabled()

    expect(boot.readConfig()).toEqual({ confirm: 'changes', enabled: false })
    expect(boot.supervisor.getStatus().enabled).toBe(false)
    expect(spawn).not.toHaveBeenCalled()
    expect(logs).toEqual([])
  })

  it('honors a persisted toggle with no runtime: settles unconfigured, never spawns', async () => {
    const { boot, persist, spawn } = harness({ resolveDial: async () => REMOTE_DIAL })

    await persist({ enabled: true })

    boot.startIfPersistedEnabled()

    await vi.waitFor(() => expect(boot.supervisor.getStatus().state).toBe('unconfigured'))
    expect(boot.supervisor.getStatus().enabled).toBe(true)
    expect(spawn).not.toHaveBeenCalled()
  })
})
