import { atom } from 'nanostores'

import { setClientDeviceId } from '@/lib/client-identity'

import { type BrowserDepsProgress, type BrowserDepsReport } from '../../electron/browser-deps'
import { type ComputerUseEvent, type ComputerUseReport } from '../../electron/toolhost-computer-use'
import type { ToolhostConfigPatch, ToolhostConfigWire } from '../../electron/toolhost-config'
import type { ToolhostPrompt } from '../../electron/toolhost-prompts'
import type { ToolhostStatus } from '../../electron/toolhost-supervisor'

// The renderer's cache of the ToolHost supervisor's status (Electron owns the
// child process and is authoritative — main pushes every state change; this
// atom mirrors those pushes and the initial fetch, deciding nothing itself).
const bridge = typeof window === 'undefined' ? undefined : window.hermesDesktop?.toolhost

export const $toolhostStatus = atom<ToolhostStatus | null>(null)
export const $toolhostConfig = atom<null | ToolhostConfigWire>(null)
export const $toolhostBridgeAvailable = atom(bridge !== undefined)
/** P4: the last browser-dependency report (null = never checked on this run). */
export const $browserDeps = atom<BrowserDepsReport | null>(null)
export const $browserDepsChecking = atom(false)
export const $browserDepsProgress = atom<BrowserDepsProgress | null>(null)
/** P5: the last Computer-Use readiness report (null = never checked on this run). */
export const $computerUse = atom<ComputerUseReport | null>(null)
export const $computerUseChecking = atom(false)
/** Live install progress / grant CLI output while a long op runs. */
export const $computerUseEvent = atom<ComputerUseEvent | null>(null)
/** The grant CLI's guidance lines for the current/last grant attempt. */
export const $computerUseGrantLines = atom<string[]>([])
/** Prompts this machine's ToolHost is waiting on (modal queue, oldest first). They arrive over the
 *  ToolHost's local channel through Electron main and are answered back the same way: a secret or a
 *  consent never crosses any gateway. */
export const $toolhostPrompts = atom<ToolhostPrompt[]>([])

let subscribed = false

function addPrompt(prompt: ToolhostPrompt): void {
  const current = $toolhostPrompts.get()

  if (!current.some(row => row.id === prompt.id)) {
    $toolhostPrompts.set([...current, prompt])
  }
}

function dropPrompt(id: string): void {
  const current = $toolhostPrompts.get()

  if (current.some(row => row.id === id)) {
    $toolhostPrompts.set(current.filter(row => row.id !== id))
  }
}

/** The label's `device_id` routing hint: this machine's device id while the ToolHost is enabled. */
function syncClientDeviceId(status: null | ToolhostStatus): void {
  setClientDeviceId(status && status.enabled ? (status.deviceId ?? null) : null)
}

/** Starts the status subscription (idempotent); pulls the current state once. */
export function connectToolhost(): void {
  if (!bridge || subscribed) {
    return
  }

  subscribed = true
  $toolhostStatus.subscribe(syncClientDeviceId)
  bridge.onStatus(status => $toolhostStatus.set(status))
  bridge.onPrompt(addPrompt)
  bridge.onPromptWithdrawn(({ id }) => dropPrompt(id))
  bridge.onBrowserProgress(progress => $browserDepsProgress.set(progress))
  bridge.onComputerUseEvent(event => {
    $computerUseEvent.set(event)

    if (event.kind === 'grant_line') {
      $computerUseGrantLines.set([...$computerUseGrantLines.get(), event.line])
    }
  })

  bridge
    .getPrompts()
    .then(prompts => prompts.forEach(addPrompt))
    .catch(() => undefined)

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

/** Runs the `toolhost computer-use check` probe into $computerUse; throws on failure. */
export async function checkComputerUse(): Promise<ComputerUseReport> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  $computerUseChecking.set(true)

  try {
    const report = await bridge.computerUseCheck()
    $computerUse.set(report)

    return report
  } finally {
    $computerUseChecking.set(false)
  }
}

/** pm-ensures the pinned cua-driver on this machine; streams progress into $computerUseEvent. */
export async function installComputerUse(): Promise<ComputerUseReport> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  $computerUseEvent.set(null)

  try {
    const report = await bridge.computerUseInstall()
    $computerUse.set(report)

    return report
  } finally {
    $computerUseEvent.set(null)
  }
}

/** macOS: runs `cua-driver permissions grant`, streaming the driver's guidance
 *  lines into $computerUseGrantLines; resolves with the post-grant readiness
 *  report (TCC needs a moment after the dialog — the panel offers a re-check). */
export async function grantComputerUse(): Promise<ComputerUseReport> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  $computerUseEvent.set(null)
  $computerUseGrantLines.set([])

  try {
    const report = await bridge.computerUseGrant()
    $computerUse.set(report)

    return report
  } finally {
    $computerUseEvent.set(null)
  }
}

/** Answers one prompt on this machine; the modal closes at once. An unknown id (already withdrawn)
 *  is the ToolHost's to ignore: it fails closed on its own. */
export async function answerToolhostPrompt(id: string, value: unknown): Promise<void> {
  dropPrompt(id)
  await bridge?.answerPrompt({ id, value })
}

export async function setToolhostEnabled(enabled: boolean): Promise<ToolhostStatus> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  const status = await bridge.setEnabled(enabled)

  $toolhostStatus.set(status)

  return status
}

export async function setToolhostConfig(patch: ToolhostConfigPatch): Promise<ToolhostConfigWire> {
  if (!bridge) {
    throw new Error('toolhost bridge unavailable')
  }

  const config = await bridge.setConfig(patch)

  $toolhostConfig.set(config)

  return config
}
