import { atom } from 'nanostores'

import { pluginRest } from '@/api/plugins'

import { type BrowserDepsProgress, type BrowserDepsReport } from '../../electron/browser-deps'
import type { ToolhostConfig } from '../../electron/toolhost-config'
import { filterOwnPrompts, type ToolhostPrompt } from '../../electron/toolhost-prompts'
import type { ToolhostStatus } from '../../electron/toolhost-supervisor'

// The renderer's cache of the ToolHost supervisor's status (Electron owns the
// child process and is authoritative — main pushes every state change; this
// atom mirrors those pushes and the initial fetch, deciding nothing itself).
const bridge = typeof window === 'undefined' ? undefined : window.hermesDesktop?.toolhost

export const $toolhostStatus = atom<ToolhostStatus | null>(null)
export const $toolhostConfig = atom<ToolhostConfig | null>(null)
export const $toolhostBridgeAvailable = atom(bridge !== undefined)
/** P4: the last browser-dependency report (null = never checked on this run). */
export const $browserDeps = atom<BrowserDepsReport | null>(null)
export const $browserDepsChecking = atom(false)
export const $browserDepsProgress = atom<BrowserDepsProgress | null>(null)
/** P4: vault prompts the gateway holds for THIS device (modal queue). The queue is
 *  polled from here through the app's plugin REST door (`/api/plugins/local-run/
 *  prompts`) — same auth/profile scope as every other plugin call — but only while
 *  the ToolHost child runs: a parked prompt only exists behind a live call. */
export const $toolhostPrompts = atom<ToolhostPrompt[]>([])

let subscribed = false
let promptTimer: ReturnType<typeof setInterval> | undefined

async function pollToolhostPrompts(): Promise<void> {
  // The queue is read from the app's ACTIVE gateway connection (the plugin door's
  // scope). A ToolHost dialing some other gateway simply surfaces no prompts here
  // — that machine's answers belong to whoever watches that gateway.
  if (!bridge) {
    return
  }

  try {
    const [deviceId, body] = await Promise.all([
      bridge.getDeviceId(),
      pluginRest<{ prompts?: unknown }>('local-run', '/prompts')
    ])

    $toolhostPrompts.set(filterOwnPrompts(body.prompts, deviceId))
  } catch {
    // Gateway offline / plugin disabled / blip: keep the last list, retry next tick.
  }
}

function setToolhostPromptPolling(on: boolean): void {
  if (on && promptTimer === undefined) {
    void pollToolhostPrompts()
    promptTimer = setInterval(() => void pollToolhostPrompts(), 2000)

    return
  }

  if (!on && promptTimer !== undefined) {
    clearInterval(promptTimer)
    promptTimer = undefined
    $toolhostPrompts.set([])
  }
}

/** Starts the status subscription (idempotent); pulls the current state once. */
export function connectToolhost(): void {
  if (!bridge || subscribed) {
    return
  }

  subscribed = true
  bridge.onStatus(status => $toolhostStatus.set(status))
  bridge.onBrowserProgress(progress => $browserDepsProgress.set(progress))
  $toolhostStatus.subscribe(status => setToolhostPromptPolling(status?.state === 'running'))

  bridge
    .getStatus()
    .then(status => $toolhostStatus.set(status))
    .catch(() => undefined)

  bridge
    .getConfig()
    .then(config => $toolhostConfig.set(config))
    .catch(() => undefined)
}

/** Runs the `toolhost deps check` probe into $browserDeps; throws on failure. */
export async function checkBrowserDeps(): Promise<BrowserDepsReport> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  $browserDepsChecking.set(true)

  try {
    const report = await bridge.browserCheck()
    $browserDeps.set(report)

    return report
  } finally {
    $browserDepsChecking.set(false)
  }
}

/** Installs what the report is missing (Node rides along only when chosen). */
export async function installBrowserDeps(withNode: boolean): Promise<BrowserDepsReport> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  $browserDepsProgress.set(null)

  try {
    const report = await bridge.browserInstall(withNode)
    $browserDeps.set(report)

    return report
  } finally {
    $browserDepsProgress.set(null)
  }
}

/** Answers one vault prompt through the plugin REST door; the modal closes
 *  optimistically (the wait may already be gone — the gateway answers 404 and the
 *  next poll redraws whatever is still pending). */
export async function answerToolhostPrompt(promptId: string, value: unknown): Promise<void> {
  $toolhostPrompts.set($toolhostPrompts.get().filter(p => p.prompt_id !== promptId))
  await pluginRest<{ ok: boolean }>('local-run', '/prompts/answer', {
    body: { prompt_id: promptId, value },
    method: 'POST'
  }).catch(() => undefined)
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
