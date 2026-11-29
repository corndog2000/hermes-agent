/**
 * toolhost-boot.ts
 *
 * The ToolHost wiring for Electron main (fork: `python -m toolhost` device-side
 * tool runner). Electron owns this child's lifecycle outright (no
 * launchd/service unit): the child dials the gateway's local-run plugin over WS
 * itself; the app only spawns, restarts with backoff, and stops it on quit.
 * The toggle and the confirm policy live in the machine ui-preferences store
 * (toolhost-config.ts); the dial URL and its credentials always come from the
 * primary connection (toolhost-dial.ts). The LOCALRUN_* contract is evaluated
 * per spawn and handed to the ToolHost child alone. LOCALRUN_DEVICE_ID is
 * deliberately unset — the toolhost persists its own id. The child's prompts
 * ride its stdio to this process (toolhost-prompts.ts), never the gateway.
 *
 * main.ts supplies the machine facts it owns (env, the log sink, spawn, the
 * Hermes-home/source-root ladder, the dial derivation, the tree-kill, ipcMain,
 * the renderer URL) and keeps the lifecycle calls: the boot toggle, the
 * gateway-follow hooks and the quit teardown, which must join main's bounded
 * group. Same dependency-injected shape as toolhost-supervisor.ts /
 * browser-deps.ts.
 */

import { type ChildProcess, type SpawnOptions } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { processStartMarker } from './backend-claim'
import { buildDesktopBackendEnv } from './backend-env'
import { type BrowserDepsManager, createBrowserDepsManager } from './browser-deps'
import { writeSecretFileAtomic } from './hardening'
import { type ComputerUseManager, createComputerUseManager } from './toolhost-computer-use'
import { DEFAULT_TOOLHOST_CONFIRM, readToolhostConfig, type ToolhostConfig, type ToolhostConfigStore } from './toolhost-config'
import type { ToolhostDial } from './toolhost-dial'
import { readToolhostDeviceId, registerToolhostIpc } from './toolhost-ipc'
import { createToolhostOwnership } from './toolhost-ownership'
import { createToolhostPromptBroker } from './toolhost-prompts'
import { resolveToolhostRuntime } from './toolhost-runtime'
import { createToolhostSupervisor, type ToolhostSupervisor } from './toolhost-supervisor'
import { uiPreferencesPath, uiPreferencesRoot } from './ui-preferences'

interface IpcMainHandleLike {
  handle(channel: string, listener: (event: unknown, ...args: unknown[]) => unknown): void
}

export interface ToolhostBootDeps {
  /** process.env: the runtime ladder reads it and the child env builds on it. */
  env: NodeJS.ProcessEnv
  /** The machine's Hermes home: its ui-preferences store holds the config, and
   *  the child gets it as HERMES_HOME so its `local-run/device_id` is the one
   *  Desktop reads. */
  hermesHome: string
  /** The crash-safe ownership record (toolhost-ownership.ts), in userData. */
  ownershipFile: string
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
  /** main's Windows tree-kill (`taskkill /T /F`). */
  forceKillProcessTree: (pid: number) => void
  /** main's ipc registry; the settings IPC (toolhost-ipc.ts) registers here. */
  ipcMain: IpcMainHandleLike
  /** The app renderer's URL: the toolhost IPC answers only its main frame. */
  rendererUrl: () => string
  /** Per-spawn dial URL + credentials (toolhost-dial.ts) of the primary
   *  connection; null with nothing to follow, throws when it is refused. */
  resolveDial: () => Promise<ToolhostDial | null>
  /** Injectable for tests; backend-claim.ts's probe by default. */
  processStartMarker?: (pid: number) => Promise<string>
}

export interface ToolhostBoot {
  /** The P4 browser-dependency probe (checks/installs Chromium via pm). */
  browserDeps: BrowserDepsManager
  /** The P5 Computer-Use probe (checks/installs cua-driver via pm). */
  computerUse: ComputerUseManager
  /** main's quit teardown joins this `stop()` to its bounded 7 s group. */
  supervisor: ToolhostSupervisor
  /** Fresh LOCALRUN_* bridge values for the next spawn; null when there is
   *  nowhere to dial. */
  toolhostEnv: () => Promise<Record<string, string> | null>
  /** Read the settings (a failed read logs and reports an off, default config). */
  readConfig: () => ToolhostConfig
  /** Boot step: start the child only when the toggle is on. */
  startIfPersistedEnabled: () => void
  /** The followed gateway changed (primary switch, sign-out): the child
   *  re-dials with fresh credentials. */
  refollowGateway: () => Promise<void>
  /** A gateway came up (the primary backend is ready): a child that settled at
   *  'unconfigured' with nowhere to dial tries again. */
  retryDial: () => void
}

export function createToolhostBoot(deps: ToolhostBootDeps): ToolhostBoot {
  const store: ToolhostConfigStore = { preferencesFile: uiPreferencesPath(uiPreferencesRoot(deps.hermesHome)) }
  const deviceDir = path.join(deps.hermesHome, 'local-run')

  const readConfig = (): ToolhostConfig => {
    try {
      return readToolhostConfig(store)
    } catch (error) {
      deps.log(`[toolhost] preferences read failed: ${error instanceof Error ? error.message : String(error)}`)

      return { confirm: DEFAULT_TOOLHOST_CONFIRM, enabled: false }
    }
  }

  /** LOCALRUN_* values evaluated fresh for every spawn and handed to the child
   *  alone. The ToolHost runs the agent's shells, so it pops the credential
   *  ones from its own environment once read (toolhost/config.py
   *  SECRET_ENV_KEYS); none of them is ever published on process.env. */
  const toolhostEnv = async (): Promise<Record<string, string> | null> => {
    const config = readConfig()
    let dial: ToolhostDial | null

    try {
      dial = await deps.resolveDial()
    } catch (error) {
      supervisor.setIdentity({ gateway: null })

      throw error
    }

    supervisor.setIdentity({ gateway: dial?.gateway ?? null })

    if (!dial) {
      return null
    }

    return {
      LOCALRUN_CONFIRM: config.confirm,
      LOCALRUN_DEVICE_NAME: os.hostname(),
      LOCALRUN_WS_HEADERS: JSON.stringify(dial.headers),
      LOCALRUN_WS_URL: dial.url,
      ...(dial.ticket ? { LOCALRUN_WS_TICKET: dial.ticket } : {})
    }
  }

  /** Same source roots as the backend ladder's dev rungs, in precedence order. */
  const sourceRoots = (): string[] => {
    return [
      deps.env.HERMES_DESKTOP_HERMES_ROOT && path.resolve(deps.env.HERMES_DESKTOP_HERMES_ROOT),
      !deps.isPackaged && deps.isSourceRoot(deps.sourceRepoRoot) ? deps.sourceRepoRoot : null,
      deps.isSourceRoot(deps.activeHermesRoot) ? deps.activeHermesRoot : null
    ].filter((root): root is string => Boolean(root))
  }

  // main's backend env contract (PYTHONHOME cleared, PYTHONUTF8, store-first
  // PATH) plus the app's own HERMES_HOME, for the ToolHost and both probes:
  // the child's device id, pm stores and config land where Desktop looks.
  const childEnv: NodeJS.ProcessEnv = {
    ...deps.env,
    ...buildDesktopBackendEnv({ currentEnv: deps.env }),
    HERMES_HOME: deps.hermesHome
  }

  const ownership = createToolhostOwnership({
    killTree: pid => {
      if (process.platform === 'win32') {
        deps.forceKillProcessTree(pid)

        return
      }

      try {
        process.kill(-pid, 'SIGTERM')
      } catch {
        process.kill(pid, 'SIGTERM')
      }
    },
    log: deps.log,
    processStartMarker: deps.processStartMarker ?? (pid => processStartMarker(pid)),
    read: () => {
      try {
        return fs.readFileSync(deps.ownershipFile, 'utf8')
      } catch {
        return null
      }
    },
    write: contents => writeSecretFileAtomic(deps.ownershipFile, contents)
  })

  // A crashed predecessor's child must be gone before this launch's child
  // dials with the same device id.
  const reaped = ownership.reapOrphans()

  const resolveRuntime = async () => {
    await reaped

    return resolveToolhostRuntime({ env: deps.env, sourceRoots })
  }

  const prompts = createToolhostPromptBroker({ log: deps.log })

  const supervisor = createToolhostSupervisor({
    env: childEnv,
    forceKillProcessTree: deps.forceKillProcessTree,
    log: deps.log,
    prompts,
    resolveRuntime,
    spawn: (command, args, options) => {
      const child = deps.spawn(command, args, options)

      void ownership.track(child)

      return child
    },
    toolhostEnv
  })

  // The renderer labels its turns with the device id, so the status carries
  // it: known from a previous run at boot, or written by the first child.
  const refreshDeviceId = async (): Promise<void> => {
    supervisor.setIdentity({ deviceId: await readToolhostDeviceId(deviceDir) })
  }

  void refreshDeviceId()
  supervisor.onStatusChanged(status => {
    if (status.state === 'running') {
      void refreshDeviceId()
    }
  })

  // P4: the browser-dependency probe (checks/installs Chromium via pm in the
  // toolhost's own runtime).
  const browserDeps = createBrowserDepsManager({ env: childEnv, log: deps.log, resolveRuntime, spawn: deps.spawn })

  // P5: the Computer-Use probe (checks/installs cua-driver via pm in the
  // toolhost's own runtime; macOS TCC grants ride `cua-driver permissions grant`).
  const computerUse = createComputerUseManager({ env: childEnv, log: deps.log, resolveRuntime, spawn: deps.spawn })

  registerToolhostIpc({
    // A confirm-policy change must reach the child: it read its env at spawn.
    afterConfigSaved: () => supervisor.restart(),
    browserDeps,
    computerUse,
    config: store,
    ipcMain: deps.ipcMain,
    prompts,
    readDeviceId: () => readToolhostDeviceId(deviceDir),
    rendererUrl: deps.rendererUrl,
    supervisor
  })

  return {
    browserDeps,
    computerUse,
    readConfig,
    refollowGateway: () => supervisor.restart(),
    retryDial: () => {
      if (supervisor.getStatus().state === 'unconfigured') {
        void supervisor.restart()
      }
    },
    startIfPersistedEnabled: () => {
      // A machine without a python, or with nowhere to dial yet, settles at
      // 'unconfigured'; the panel offers the lever, and the gateway-follow
      // hooks retry once a connection is up.
      if (readConfig().enabled) {
        void supervisor.setEnabled(true)
      }
    },
    supervisor,
    toolhostEnv
  }
}
