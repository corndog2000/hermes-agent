/**
 * toolhost-boot.test.ts
 *
 * The wiring main.ts hands to toolhost-boot.ts, minus a live Electron: the
 * machine's ui-preferences store plus the token's secret file are the config's
 * home, the LOCALRUN_* bridge values are evaluated per spawn and handed to the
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

interface Harness {
  boot: ToolhostBoot
  channels: string[]
  env: NodeJS.ProcessEnv
  hermesHome: string
  logs: string[]
  persist: (patch: ToolhostConfigPatch) => Promise<unknown>
  spawn: ReturnType<typeof vi.fn>
}

const secrets = {
  decrypt: (secret: unknown) => (secret && typeof secret === 'object' && 'value' in secret ? String(secret.value) : ''),
  encrypt: (plain: string) => ({ encoding: 'plain', value: plain })
}

/** main's contribution in one call: a temp HERMES_HOME/userData and fake machine facts. */
function harness(options: { env?: NodeJS.ProcessEnv; resolveDial?: (url: string) => Promise<ToolhostDial>; runtime?: boolean } = {}): Harness {
  const hermesHome = mkdtempSync(join(tmpdir(), 'toolhost-boot-'))

  tempHomes.push(hermesHome)

  if (options.runtime) {
    // A source checkout the runtime ladder accepts as the dev rung.
    mkdirSync(join(hermesHome, 'checkout', 'hermes_cli'), { recursive: true })
    writeFileSync(join(hermesHome, 'checkout', 'hermes_cli', 'main.py'), '')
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

  const store = {
    preferencesFile: uiPreferencesPath(uiPreferencesRoot(hermesHome)),
    secrets,
    tokenFile: join(hermesHome, 'toolhost-token.json'),
    writeSecretFile: (file: string, contents: string) => writeFileSync(file, contents)
  }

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
    secrets,
    sourceRepoRoot: join(hermesHome, 'checkout'),
    spawn,
    tokenFile: store.tokenFile,
    ...(options.resolveDial ? { resolveDial: options.resolveDial } : {})
  })

  return { boot, channels, env, hermesHome, logs, persist: patch => writeToolhostConfig(store, patch), spawn }
}

afterEach(() => {
  for (const dir of tempHomes.splice(0)) {
    rmSync(dir, { force: true, recursive: true })
  }
})

describe('createToolhostBoot', () => {
  it('reads the settings per spawn and keeps the token off process.env', async () => {
    const { boot, env, persist } = harness()

    await persist({ enabled: true, token: 'tok-1', wsUrl: 'wss://gw/local-run' })

    expect(await boot.toolhostEnv()).toEqual({
      LOCALRUN_DEVICE_NAME: hostname(),
      LOCALRUN_TOKEN: 'tok-1',
      LOCALRUN_WS_HEADERS: '{}',
      LOCALRUN_WS_URL: 'wss://gw/local-run'
    })
    expect(env.LOCALRUN_TOKEN).toBeUndefined()
    expect(env.LOCALRUN_WS_URL).toBeUndefined()
  })

  it('derives the dial per spawn — a remote ticket is minted fresh each time', async () => {
    let mints = 0

    const { boot, persist } = harness({
      resolveDial: async url => ({ headers: { Cookie: 's=1' }, url: `${url}?ticket=t${(mints += 1)}` })
    })

    await persist({ enabled: true, wsUrl: 'wss://hg.example/api/plugins/local-run/ws' })

    expect((await boot.toolhostEnv())?.LOCALRUN_WS_URL).toBe('wss://hg.example/api/plugins/local-run/ws?ticket=t1')

    const second = await boot.toolhostEnv()

    expect(second?.LOCALRUN_WS_URL).toBe('wss://hg.example/api/plugins/local-run/ws?ticket=t2')
    expect(second?.LOCALRUN_WS_HEADERS).toBe('{"Cookie":"s=1"}')
  })

  it('reports nowhere to dial when neither a persisted URL nor a connection exists', async () => {
    const { boot } = harness()

    expect(await boot.toolhostEnv()).toBeNull()
  })

  it('spawns the child under the backend env contract with the app HERMES_HOME', async () => {
    const { boot, hermesHome, persist, spawn } = harness({ env: { PYTHONHOME: '/stale/python' }, runtime: true })

    await persist({ enabled: true, wsUrl: 'wss://gw/local-run' })
    boot.startIfPersistedEnabled()

    await vi.waitFor(() => expect(spawn).toHaveBeenCalledTimes(1))

    const env = (spawn.mock.calls[0][2] as SpawnOptions).env as Record<string, string>

    // Desktop reads <HERMES_HOME>/local-run/device_id; the child must persist it there.
    expect(env.HERMES_HOME).toBe(hermesHome)
    expect(env.PYTHONHOME).toBe('')
    expect(env.PYTHONUTF8).toBe('1')
    expect(env.LOCALRUN_WS_URL).toBe('wss://gw/local-run')
    // Exit before disabling, so the stop never signals a real process group.
    const child: EventEmitter = spawn.mock.results[0].value

    child.emit('exit', 0, null)
    await boot.supervisor.setEnabled(false)
  })

  it('registers the settings IPC on the injected ipcMain', () => {
    const { channels } = harness()

    expect(channels).toEqual(
      expect.arrayContaining([
        'hermes:toolhost:get-config',
        'hermes:toolhost:get-status',
        'hermes:toolhost:set-config',
        'hermes:toolhost:set-enabled'
      ])
    )
  })

  it('starts nothing while the persisted toggle is off', () => {
    const { boot, logs, spawn } = harness()

    boot.startIfPersistedEnabled()

    expect(boot.readConfig()).toEqual({ enabled: false, token: '', wsUrl: '' })
    expect(boot.supervisor.getStatus().enabled).toBe(false)
    expect(spawn).not.toHaveBeenCalled()
    expect(logs).toEqual([])
  })

  it('honors a persisted toggle with no runtime: settles unconfigured, never spawns', async () => {
    const { boot, persist, spawn } = harness()

    await persist({ enabled: true, token: 'tok-1', wsUrl: 'wss://gw/local-run' })

    boot.startIfPersistedEnabled()

    await vi.waitFor(() => expect(boot.supervisor.getStatus().state).toBe('unconfigured'))
    expect(boot.supervisor.getStatus().enabled).toBe(true)
    expect(spawn).not.toHaveBeenCalled()
  })
})
