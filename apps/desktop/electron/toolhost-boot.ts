/**
 * toolhost-boot.ts
 *
 * The ToolHost wiring for Electron main (fork: `python -m toolhost` device-side
 * tool runner). Electron owns this child's lifecycle outright (no
 * launchd/service unit): the child dials the gateway's local-run plugin over WS
 * itself; the app only spawns, restarts with backoff, and stops it on quit.
 * Config lives in the machine ui-preferences store (token sealed with the
 * keyring); the LOCALRUN_* contract is evaluated per spawn and scoped to the
 * ToolHost child. LOCALRUN_DEVICE_ID is deliberately unset — the toolhost
 * persists its own id.
 *
 * main.ts supplies the machine facts it owns (env, the log sink, spawn, the
 * Hermes-home/source-root ladder, ipcMain) and keeps the lifecycle calls: the
 * boot toggle and the quit teardown, which must join main's bounded group.
 * Same dependency-injected shape as toolhost-supervisor.ts / browser-deps.ts.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import os from 'node:os'
import path from 'node:path'

import { type BrowserDepsManager, createBrowserDepsManager } from './browser-deps'
import { type ComputerUseManager, createComputerUseManager } from './toolhost-computer-use'
import { readToolhostConfig, type ToolhostConfig, type ToolhostCrypto } from './toolhost-config'
import { registerToolhostIpc } from './toolhost-ipc'
import { resolveToolhostRuntime } from './toolhost-runtime'
import { createToolhostSupervisor, type ToolhostSupervisor } from './toolhost-supervisor'
import { uiPreferencesPath, uiPreferencesRoot } from './ui-preferences'

interface IpcMainHandleLike {
  handle(channel: string, listener: (event: unknown, ...args: unknown[]) => unknown): void
}

export interface ToolhostBootDeps {
  /** process.env for runtime resolution; the LOCALRUN_* bridge values are NOT
   *  published here — they ride per-spawn through the supervisor's toolhostEnv. */
  env: NodeJS.ProcessEnv
  /** Keyring seal for the token at rest (Electron safeStorage in main). */
  crypto?: ToolhostCrypto
  /** The machine's Hermes home: its ui-preferences store holds the config. */
  hermesHome: string
  /** main's source probe: a root that holds a real Hermes checkout. */
  isSourceRoot: (root: string) => boolean
  /** main's `app.isPackaged || HERMES_DESKTOP_IS_PACKAGED` — dev-only source rung. */
  isPackaged: boolean
  /** The log sink main keeps (rememberLog). */
  log: (message: string) => void
  /** `<HERMES_HOME>/hermes-agent` — the installed checkout rung. */
  activeHermesRoot: string
  /** The repository the unpackaged app runs from — the dev source rung. */
  sourceRepoRoot: string
  spawn: (command: string, args: readonly string[], options: SpawnOptions) => ChildProcess
  /** main's ipc registry; the settings IPC (toolhost-ipc.ts) registers here. */
  ipcMain: IpcMainHandleLike
  /** Final touch on the dial URL per spawn. main injects the remote-OAuth
   *  ticket: when the persisted wsUrl points at the active remote OAuth
   *  gateway, a single-use WS ticket (minted through the app's sign-in) rides
   *  the query string, so the child authenticates with the SAME sign-in and
   *  needs no secret of its own. A rejected handshake exits the child, the
   *  supervisor respawns, and the fresh spawn mints a fresh ticket. */
  decorateWsUrl?: (wsUrl: string) => Promise<string>
  /** Per-spawn handshake headers for the remote-OAuth connection (session
   *  headers the app itself would ride on its gateway WS). The reverse proxy
   *  in front of a remote gateway challenges EVERY websocket upgrade, so the
   *  ticket alone may not be enough; the child dials with the same sign-in
   *  headers. Serialized to LOCALRUN_WS_HEADERS; empty when the connection
   *  is local or not OAuth. */
  wsHeaders?: () => Promise<Record<string, string>>
}

export interface ToolhostBoot {
  /** The P4 browser-dependency probe (checks/installs Chromium via pm). */
  browserDeps: BrowserDepsManager
  /** The P5 Computer-Use probe (checks/installs cua-driver via pm). */
  computerUse: ComputerUseManager
  /** main's quit teardown joins this `stop()` to its bounded 7 s group. */
  supervisor: ToolhostSupervisor
  /** Fresh LOCALRUN_* bridge values for the next spawn (scoped to the child). */
  toolhostEnv: () => Promise<Record<string, string>>
  /** Read the machine store (a failed read logs and reports an off, empty config). */
  readConfig: () => ToolhostConfig
  /** Boot step: start the child only when the toggle is on. */
  startIfPersistedEnabled: () => void
}

export function createToolhostBoot(deps: ToolhostBootDeps): ToolhostBoot {
  const preferencesFile = uiPreferencesPath(uiPreferencesRoot(deps.hermesHome))

  const readConfig = (): ToolhostConfig => {
    try {
      return readToolhostConfig(preferencesFile, deps.crypto)
    } catch (error) {
      deps.log(`[toolhost] preferences read failed: ${error instanceof Error ? error.message : String(error)}`)

      return { enabled: false, token: '', wsUrl: '' }
    }
  }

  /** LOCALRUN_* values evaluated fresh for every spawn. Unconditional: empty
   *  values override ambient junk, and a later toggle-on sees the persisted
   *  URL/token. Scoped to the ToolHost child — the token never lands on
   *  process.env, where every other child of the app (the agent-driven shells
   *  included) would inherit it. */
  const toolhostEnv = async (): Promise<Record<string, string>> => {
    const config = readConfig()
    const decorate = deps.decorateWsUrl ?? (async (wsUrl: string) => wsUrl)
    const env: Record<string, string> = {
      LOCALRUN_DEVICE_NAME: os.hostname(),
      LOCALRUN_TOKEN: config.token,
      LOCALRUN_WS_URL: await decorate(config.wsUrl)
    }

    if (deps.wsHeaders) {
      env.LOCALRUN_WS_HEADERS = JSON.stringify(await deps.wsHeaders())
    }

    return env
  }

  /** Same source roots as the backend ladder's dev rungs, in precedence order. */
  const sourceRoots = (): string[] => {
    return [
      deps.env.HERMES_DESKTOP_HERMES_ROOT && path.resolve(deps.env.HERMES_DESKTOP_HERMES_ROOT),
      !deps.isPackaged && deps.isSourceRoot(deps.sourceRepoRoot) ? deps.sourceRepoRoot : null,
      deps.isSourceRoot(deps.activeHermesRoot) ? deps.activeHermesRoot : null
    ].filter((root): root is string => Boolean(root))
  }

  const resolveRuntime = () => resolveToolhostRuntime({ env: deps.env, sourceRoots })

  const supervisor = createToolhostSupervisor({
    env: deps.env,
    log: deps.log,
    resolveRuntime,
    spawn: deps.spawn,
    toolhostEnv
  })

  // P4: the browser-dependency probe (checks/installs Chromium via pm in the
  // toolhost's own runtime). The vault-prompt queue rides the renderer's plugin
  // REST door (src/store/toolhost.ts); main only answers which device id this
  // machine's toolhost persists.
  const browserDeps = createBrowserDepsManager({
    env: deps.env,
    log: deps.log,
    resolveRuntime,
    spawn: deps.spawn
  })

  // P5: the Computer-Use probe (checks/installs cua-driver via pm in the
  // toolhost's own runtime; macOS TCC grants ride `cua-driver permissions grant`).
  const computerUse = createComputerUseManager({
    env: deps.env,
    log: deps.log,
    resolveRuntime,
    spawn: deps.spawn
  })

  registerToolhostIpc({
    afterConfigSaved: async () => {
      // A URL/token change must reach a live child: it read its env at spawn
      // (the provider re-reads the store on every future spawn).
      if (supervisor.getStatus().pid !== null) {
        await supervisor.stop()
        await supervisor.start()
      }
    },
    browserDeps,
    computerUse,
    crypto: deps.crypto,
    deviceDir: path.join(deps.hermesHome, 'local-run'),
    ipcMain: deps.ipcMain,
    preferencesFile,
    supervisor
  })

  return {
    browserDeps,
    computerUse,
    readConfig,
    startIfPersistedEnabled: () => {
      // A machine without a python simply settles at 'unconfigured'; the panel
      // offers the lever. The bridge values are read fresh at spawn, so the
      // toggle-on path needs no env step.
      if (readConfig().enabled) {
        void supervisor.setEnabled(true)
      }
    },
    supervisor,
    toolhostEnv
  }
}
