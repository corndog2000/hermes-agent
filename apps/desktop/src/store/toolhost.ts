import { atom } from 'nanostores'

import type { ToolhostConfig } from '../../electron/toolhost-config'
import type { ToolhostStatus } from '../../electron/toolhost-supervisor'

// The renderer's cache of the ToolHost supervisor's status (Electron owns the
// child process and is authoritative — main pushes every state change; this
// atom mirrors those pushes and the initial fetch, deciding nothing itself).
const bridge = typeof window === 'undefined' ? undefined : window.hermesDesktop?.toolhost

export const $toolhostStatus = atom<ToolhostStatus | null>(null)
export const $toolhostConfig = atom<ToolhostConfig | null>(null)
export const $toolhostBridgeAvailable = atom(bridge !== undefined)

let subscribed = false

/** Starts the status subscription (idempotent); pulls the current state once. */
export function connectToolhost(): void {
  if (!bridge || subscribed) {
    return
  }

  subscribed = true
  bridge.onStatus(status => $toolhostStatus.set(status))

  bridge
    .getStatus()
    .then(status => $toolhostStatus.set(status))
    .catch(() => undefined)

  bridge
    .getConfig()
    .then(config => $toolhostConfig.set(config))
    .catch(() => undefined)
}

export async function setToolhostEnabled(enabled: boolean): Promise<ToolhostStatus> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  const status = await bridge.setEnabled(enabled)

  $toolhostStatus.set(status)

  return status
}

export async function setToolhostConfig(patch: { token?: string; wsUrl?: string }): Promise<ToolhostConfig> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  const config = await bridge.setConfig(patch)

  $toolhostConfig.set(config)

  return config
}
