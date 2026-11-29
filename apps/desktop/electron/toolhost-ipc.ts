// ToolHost IPC (toolhost-supervisor.ts / toolhost-config.ts / toolhost-prompts.ts /
// browser-deps.ts / toolhost-computer-use.ts) for the renderer: status reads,
// the enable toggle and confirm policy, the local prompt channel, the
// browser-dependency probe, the Computer Use probe, and this machine's toolhost
// device id. Persisting goes through the machine ui-preferences store; every
// supervisor state change and prompt event is pushed to all windows
// (ui-preferences' broadcast pattern).
//
// Every handler answers only the app's own renderer: the main frame of an app
// window at the renderer URL (hud-modifier.ts's check). An embedded or
// navigated-away frame can neither flip the toggle nor answer a prompt.

import { readFile } from 'node:fs/promises'

import { BrowserWindow, type IpcMainInvokeEvent } from 'electron'

import type { BrowserDepsManager, BrowserDepsReport } from './browser-deps'
import type { ComputerUseManager, ComputerUseReport } from './toolhost-computer-use'
import type { ToolhostConfigPatch, ToolhostConfigStore, ToolhostConfigWire } from './toolhost-config'
import { isToolhostConfirmMode, readToolhostConfig, writeToolhostConfig } from './toolhost-config'
import type { ToolhostPrompt, ToolhostPromptBroker } from './toolhost-prompts'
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
  /** The local prompt channel of the running child. */
  prompts: ToolhostPromptBroker
  /** The settings' home: the machine store. */
  config: ToolhostConfigStore
  /** This machine's persisted toolhost device id; null before its first run. */
  readDeviceId: () => Promise<string | null>
  /** The app renderer's URL (dev server or index.html); senders must match it. */
  rendererUrl: () => string
  /** Main restarts the child so a fresh confirm policy reaches its next spawn. */
  afterConfigSaved?: () => Promise<void> | void
}

const patchFrom = (payload: unknown): ToolhostConfigPatch => {
  const source = payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
  const patch: ToolhostConfigPatch = {}

  if (typeof source.enabled === 'boolean') {
    patch.enabled = source.enabled
  }

  if (isToolhostConfirmMode(source.confirm)) {
    patch.confirm = source.confirm
  }

  return patch
}

/** The sender is the main frame of a live app window showing the renderer. */
export function isTrustedToolhostSender(event: IpcMainInvokeEvent, rendererUrl: string): boolean {
  const win = BrowserWindow.fromWebContents(event.sender)

  if (!win || win.isDestroyed() || !event.senderFrame || event.senderFrame !== event.sender.mainFrame) {
    return false
  }

  try {
    const expected = new URL(rendererUrl)
    const url = new URL(event.senderFrame.url)

    return url.protocol === expected.protocol && url.host === expected.host && url.pathname === expected.pathname
  } catch {
    return false
  }
}

function broadcast(channel: string, payload: unknown): void {
  for (const window of BrowserWindow.getAllWindows()) {
    // A quit-time state change can race window teardown; a dead window
    // hearing nothing is fine, a throw would wedge the teardown.
    if (!window.isDestroyed()) {
      window.webContents.send(channel, payload)
    }
  }
}

export function registerToolhostIpc(deps: ToolhostIpcDeps): void {
  const { browserDeps, computerUse, config, prompts, supervisor } = deps

  const handle = (channel: string, listener: (payload: unknown) => unknown): void => {
    deps.ipcMain.handle(`hermes:toolhost:${channel}`, (event, payload) => {
      if (!isTrustedToolhostSender(event as IpcMainInvokeEvent, deps.rendererUrl())) {
        throw new Error(`hermes:toolhost:${channel} refused an untrusted sender`)
      }

      return listener(payload)
    })
  }

  supervisor.onStatusChanged(status => broadcast('hermes:toolhost:status', status))
  browserDeps.onProgressChanged(progress => broadcast('hermes:toolhost:browser-progress', progress))
  computerUse.onEvent(event => broadcast('hermes:toolhost:computer-use-event', event))
  prompts.onPrompt(prompt => broadcast('hermes:toolhost:prompt', prompt))
  prompts.onWithdrawn(id => broadcast('hermes:toolhost:prompt-withdrawn', { id }))

  handle('get-status', () => supervisor.getStatus())
  handle('get-config', (): ToolhostConfigWire => readToolhostConfig(config))

  handle('set-enabled', async payload => {
    const enabled = Boolean((payload as { enabled?: unknown } | undefined)?.enabled)

    await writeToolhostConfig(config, { enabled })

    return supervisor.setEnabled(enabled)
  })

  handle('set-config', async (payload): Promise<ToolhostConfigWire> => {
    const before = readToolhostConfig(config)
    const patch = patchFrom(payload)
    const saved = await writeToolhostConfig(config, patch)

    // A toggle flip spawns or stops with the saved values; otherwise a policy
    // change restarts the child, which read LOCALRUN_CONFIRM at spawn.
    if (patch.enabled !== undefined && patch.enabled !== supervisor.getStatus().enabled) {
      await supervisor.setEnabled(patch.enabled)
    } else if (saved.confirm !== before.confirm) {
      await deps.afterConfigSaved?.()
    }

    return saved
  })

  // ── Local prompt channel (toolhost-prompts.ts) ──────────────────────────
  handle('get-prompts', (): ToolhostPrompt[] => prompts.list())
  handle('answer-prompt', payload => {
    const { id, value } = (payload ?? {}) as { id?: unknown; value?: unknown }

    if (typeof id !== 'string') {
      throw new Error('answer-prompt needs a prompt id')
    }

    prompts.answer(id, value)
  })

  // ── P4: browser onboarding ──────────────────────────────────────────────
  handle('browser-check', async () => browserDeps.check())
  handle('browser-install', async (payload): Promise<BrowserDepsReport> => {
    const withNode = Boolean((payload as { withNode?: unknown } | undefined)?.withNode)

    return await browserDeps.install(withNode)
  })

  // ── P5: Computer Use onboarding (cua-driver install + macOS grants) ─────
  handle('computer-use-check', async (): Promise<ComputerUseReport> => computerUse.check())
  handle('computer-use-install', async () => computerUse.install())
  handle('computer-use-grant', async () => computerUse.grant())

  // The renderer labels its turns with this device id (the gateway routes a
  // labelled turn to this machine's toolhost).
  handle('get-device-id', () => deps.readDeviceId())
}

/** `<deviceDir>/device_id`, trimmed; null when the toolhost has never run here
 *  or the file holds something the turn label could not carry. */
export async function readToolhostDeviceId(deviceDir: string): Promise<string | null> {
  try {
    const value = (await readFile(`${deviceDir.replace(/[\\/]+$/, '')}/device_id`, 'utf8')).trim()

    return /^[A-Za-z0-9._-]{1,128}$/.test(value) ? value : null
  } catch {
    return null
  }
}
