// ToolHost IPC (toolhost-supervisor.ts / toolhost-config.ts / browser-deps.ts /
// toolhost-computer-use.ts) for the renderer: status reads, the enable toggle,
// the gateway WS URL + token fields, the browser-dependency probe, the Computer
// Use probe, and this machine's toolhost device id.
// Persisting goes through the machine ui-preferences store; every supervisor
// state change is pushed to all windows as `hermes:toolhost:status`
// (ui-preferences' broadcast pattern).

import { readFile } from 'node:fs/promises'

import { BrowserWindow } from 'electron'

import type { BrowserDepsManager, BrowserDepsReport } from './browser-deps'
import type { ComputerUseManager, ComputerUseReport } from './toolhost-computer-use'
import type { ToolhostConfig, ToolhostConfigPatch, ToolhostCrypto } from './toolhost-config'
import { readToolhostConfig, writeToolhostConfig } from './toolhost-config'
import type { ToolhostSupervisor } from './toolhost-supervisor'

interface IpcMainHandleLike {
  handle(channel: string, listener: (event: unknown, ...args: unknown[]) => unknown): void
}

export interface ToolhostIpcDeps {
  ipcMain: IpcMainHandleLike
  supervisor: ToolhostSupervisor
  /** The P4 browser-dependency probe (electron/browser-deps.ts). */
  browserDeps: BrowserDepsManager
  /** The P5 Computer-Use probe (electron/toolhost-computer-use.ts). */
  computerUse: ComputerUseManager
  /** The machine store file (`uiPreferencesPath(uiPreferencesRoot(home))`). */
  preferencesFile: string
  /** `<HERMES_HOME>/local-run` — where the toolhost persists `device_id`. */
  deviceDir: string
  /** Keyring seal for the token at rest (Electron safeStorage in main). */
  crypto?: ToolhostCrypto
  /** Main restarts the running child so fresh URL/token reach its next spawn. */
  afterConfigSaved?: (config: ToolhostConfig) => Promise<void> | void
}

const patchFrom = (payload: unknown): ToolhostConfigPatch => {
  const source = payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
  const patch: ToolhostConfigPatch = {}

  if (typeof source.wsUrl === 'string') {
    patch.wsUrl = source.wsUrl.trim()
  }

  if (typeof source.token === 'string') {
    patch.token = source.token
  }

  return patch
}

export function registerToolhostIpc({ afterConfigSaved, browserDeps, computerUse, crypto, deviceDir, ipcMain, preferencesFile, supervisor }: ToolhostIpcDeps): void {
  supervisor.onStatusChanged(status => {
    for (const window of BrowserWindow.getAllWindows()) {
      // A quit-time state change can race window teardown; a dead window
      // hearing nothing is fine, a throw would wedge the teardown.
      if (!window.isDestroyed()) {
        window.webContents.send('hermes:toolhost:status', status)
      }
    }
  })

  browserDeps.onProgressChanged(progress => {
    for (const window of BrowserWindow.getAllWindows()) {
      if (!window.isDestroyed()) {
        window.webContents.send('hermes:toolhost:browser-progress', progress)
      }
    }
  })

  computerUse.onEvent(event => {
    for (const window of BrowserWindow.getAllWindows()) {
      if (!window.isDestroyed()) {
        window.webContents.send('hermes:toolhost:computer-use-event', event)
      }
    }
  })

  ipcMain.handle('hermes:toolhost:get-status', () => supervisor.getStatus())
  ipcMain.handle('hermes:toolhost:get-config', () => readToolhostConfig(preferencesFile, crypto))

  ipcMain.handle('hermes:toolhost:set-enabled', async (_event, payload) => {
    const enabled = Boolean((payload as { enabled?: unknown } | undefined)?.enabled)

    await writeToolhostConfig(preferencesFile, { enabled }, crypto)

    return supervisor.setEnabled(enabled)
  })

  ipcMain.handle('hermes:toolhost:set-config', async (_event, payload) => {
    const config = await writeToolhostConfig(preferencesFile, patchFrom(payload), crypto)

    await afterConfigSaved?.(config)

    return config
  })

  // ── P4: browser onboarding + vault prompts ──────────────────────────────
  ipcMain.handle('hermes:toolhost:browser-check', async () => browserDeps.check())
  ipcMain.handle('hermes:toolhost:browser-install', async (_event, payload): Promise<BrowserDepsReport> => {
    const withNode = Boolean((payload as { withNode?: unknown } | undefined)?.withNode)

    return await browserDeps.install(withNode)
  })

  // ── P5: Computer Use onboarding (cua-driver install + macOS grants) ─────
  ipcMain.handle('hermes:toolhost:computer-use-check', async (): Promise<ComputerUseReport> => computerUse.check())
  ipcMain.handle('hermes:toolhost:computer-use-install', async () => computerUse.install())
  ipcMain.handle('hermes:toolhost:computer-use-grant', async () => computerUse.grant())

  // The prompt queue itself rides the app's plugin REST door (auth/profile scope
  // like every other plugin call); the renderer only needs this window's device
  // identity to filter it — the toolhost persists it where the child can see it.
  ipcMain.handle('hermes:toolhost:get-device-id', async (): Promise<string | null> => {
    try {
      const value = (await readFile(`${deviceDir.replace(/[\\/]+$/, '')}/device_id`, 'utf8')).trim()

      return value || null
    } catch {
      return null // no device id yet: the toolhost has never started on this machine
    }
  })
}
