// ToolHost IPC (toolhost-supervisor.ts / toolhost-config.ts) for the renderer:
// status reads, the enable toggle, and the gateway WS URL + token fields.
// Persisting goes through the machine ui-preferences store; every supervisor
// state change is pushed to all windows as `hermes:toolhost:status`
// (ui-preferences' broadcast pattern).

import { BrowserWindow } from 'electron'

import type { ToolhostConfig, ToolhostConfigPatch } from './toolhost-config'
import { readToolhostConfig, writeToolhostConfig } from './toolhost-config'
import type { ToolhostSupervisor } from './toolhost-supervisor'

interface IpcMainHandleLike {
  handle(channel: string, listener: (event: unknown, ...args: unknown[]) => unknown): void
}

export interface ToolhostIpcDeps {
  ipcMain: IpcMainHandleLike
  supervisor: ToolhostSupervisor
  /** The machine store file (`uiPreferencesPath(uiPreferencesRoot(home))`). */
  preferencesFile: string
  /** Main refreshes the LOCALRUN_* env and restarts the child if it runs. */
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

export function registerToolhostIpc({ afterConfigSaved, ipcMain, preferencesFile, supervisor }: ToolhostIpcDeps): void {
  supervisor.onStatusChanged(status => {
    for (const window of BrowserWindow.getAllWindows()) {
      // A quit-time state change can race window teardown; a dead window
      // hearing nothing is fine, a throw would wedge the teardown.
      if (!window.isDestroyed()) {
        window.webContents.send('hermes:toolhost:status', status)
      }
    }
  })

  ipcMain.handle('hermes:toolhost:get-status', () => supervisor.getStatus())
  ipcMain.handle('hermes:toolhost:get-config', () => readToolhostConfig(preferencesFile))

  ipcMain.handle('hermes:toolhost:set-enabled', async (_event, payload) => {
    const enabled = Boolean((payload as { enabled?: unknown } | undefined)?.enabled)

    await writeToolhostConfig(preferencesFile, { enabled })

    return supervisor.setEnabled(enabled)
  })

  ipcMain.handle('hermes:toolhost:set-config', async (_event, payload) => {
    const config = await writeToolhostConfig(preferencesFile, patchFrom(payload))

    await afterConfigSaved?.(config)

    return config
  })
}
