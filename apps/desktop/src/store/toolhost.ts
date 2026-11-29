import { atom } from 'nanostores'

import { $apiRequestScope, hermesApiAs, type ResolvedOwner, resolveOwnerNow } from '@/api/client'
import { pluginRest } from '@/api/plugins'

import { type BrowserDepsProgress, type BrowserDepsReport } from '../../electron/browser-deps'
import { type ComputerUseEvent, type ComputerUseReport } from '../../electron/toolhost-computer-use'
import type { ToolhostConfigPatch, ToolhostConfigWire } from '../../electron/toolhost-config'
import { filterOwnPrompts, type ToolhostPrompt } from '../../electron/toolhost-prompts'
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
/** P4: prompts the gateway holds for THIS device (modal queue). The queue is
 *  polled from here through the app's plugin REST door (`/api/plugins/local-run/
 *  prompts`) — same auth/profile scope as every other plugin call — but only while
 *  the ToolHost child runs and this window is visible: a parked prompt only exists
 *  behind a live call, and a hidden window cannot show the modal. */
export const $toolhostPrompts = atom<ToolhostPrompt[]>([])

const PROMPT_POLL_MS = 2000

let subscribed = false
let polling = false
// One timer chain at a time: a restart bumps the chain, and the old chain's
// in-flight tick stops rescheduling itself when it lands.
let pollChain = 0
let promptTimer: ReturnType<typeof setTimeout> | undefined
// Bumped whenever the queue's meaning changes under an in-flight poll (stop,
// answer, scope switch): a poll started under an older generation drops its result.
let promptGeneration = 0
// Answered ids stay hidden until a poll no longer lists them: a GET the gateway
// served before the answer's POST landed would otherwise redraw the prompt.
let answeredPrompts = new Set<string>()
// The (connection, profile) the queue was read from. Answers go back through it
// only, so a secret never reaches a gateway that did not ask for it.
let promptOwner: null | ResolvedOwner = null
let promptScope = ''
// A scope whose gateway 404'd /prompts has no local-run plugin: a missing
// capability, not a blip, so it is not polled again until the scope changes.
let missingScope: null | string = null

const scopeKey = (owner: ResolvedOwner) => `${owner.connectionId ?? ''}\n${owner.profile ?? ''}`

// hermesApi rejects with `Error("<status>: <body>")`.
const isNotFound = (error: unknown) => /^404\b/.test(error instanceof Error ? error.message : String(error))

function resetPromptQueue(): void {
  promptGeneration += 1
  answeredPrompts = new Set()
  promptOwner = null
  $toolhostPrompts.set([])
}

function applyPrompts(owner: ResolvedOwner, rows: ToolhostPrompt[]): void {
  const listed = new Set(rows.map(row => row.prompt_id))
  answeredPrompts = new Set([...answeredPrompts].filter(id => listed.has(id)))
  promptOwner = owner

  const next = rows.filter(row => !answeredPrompts.has(row.prompt_id))
  const current = $toolhostPrompts.get()

  if (next.length !== current.length || next.some((row, index) => row.prompt_id !== current[index].prompt_id)) {
    $toolhostPrompts.set(next)
  }
}

async function pollToolhostPrompts(chain: number): Promise<void> {
  promptTimer = undefined

  // Hidden: the chain ends here and visibilitychange restarts it.
  if (!bridge || chain !== pollChain || document.hidden) {
    return
  }

  // Read synchronously right before the request: pluginRest resolves the same
  // ambient scope when it is called, so `owner` is the gateway that answers.
  const owner = resolveOwnerNow()
  const scope = scopeKey(owner)

  if (scope === missingScope) {
    return
  }

  const generation = promptGeneration

  try {
    const [deviceId, body] = await Promise.all([
      bridge.getDeviceId(),
      pluginRest<{ prompts?: unknown }>('local-run', '/prompts')
    ])

    if (generation === promptGeneration) {
      applyPrompts(owner, filterOwnPrompts(body.prompts, deviceId))
    }
  } catch (error) {
    if (isNotFound(error)) {
      missingScope = scope

      return
    }
    // Gateway offline / blip: keep the last list, retry next tick.
  }

  if (chain === pollChain) {
    promptTimer = setTimeout(() => void pollToolhostPrompts(chain), PROMPT_POLL_MS)
  }
}

function restartPromptPolling(): void {
  if (!polling) {
    return
  }

  pollChain += 1
  clearTimeout(promptTimer)
  void pollToolhostPrompts(pollChain)
}

function setToolhostPromptPolling(on: boolean): void {
  if (on === polling) {
    return
  }

  polling = on

  if (on) {
    restartPromptPolling()

    return
  }

  pollChain += 1
  clearTimeout(promptTimer)
  promptTimer = undefined
  resetPromptQueue()
}

/** A gateway switch is a re-home: the outgoing gateway's prompts (and its
 *  missing-plugin verdict) must not survive into the next one. */
export function wipeToolhostPromptsForGatewaySwitch(): void {
  missingScope = null
  resetPromptQueue()
}

function onRequestScopeChange(): void {
  const next = scopeKey(resolveOwnerNow())

  if (next === promptScope) {
    return
  }

  promptScope = next
  wipeToolhostPromptsForGatewaySwitch()
  restartPromptPolling()
}

/** Starts the status subscription (idempotent); pulls the current state once. */
export function connectToolhost(): void {
  if (!bridge || subscribed) {
    return
  }

  subscribed = true
  bridge.onStatus(status => $toolhostStatus.set(status))
  bridge.onBrowserProgress(progress => $browserDepsProgress.set(progress))
  bridge.onComputerUseEvent(event => {
    $computerUseEvent.set(event)

    if (event.kind === 'grant_line') {
      $computerUseGrantLines.set([...$computerUseGrantLines.get(), event.line])
    }
  })
  promptScope = scopeKey(resolveOwnerNow())
  $apiRequestScope.listen(onRequestScopeChange)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      restartPromptPolling()
    }
  })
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

/** Answers one prompt through the scope it was read from; the modal closes
 *  optimistically. A 404 means the wait is already gone (the device side fails
 *  closed on its own); any other failure rethrows and lets the next poll redraw
 *  the prompt if the gateway still holds it. */
export async function answerToolhostPrompt(promptId: string, value: unknown): Promise<void> {
  const owner = promptOwner

  promptGeneration += 1
  answeredPrompts.add(promptId)
  $toolhostPrompts.set($toolhostPrompts.get().filter(p => p.prompt_id !== promptId))

  // The scope switched since this prompt was read: its gateway is no longer the
  // active one, so the answer is dropped instead of sent anywhere else.
  if (!owner || scopeKey(owner) !== scopeKey(resolveOwnerNow())) {
    return
  }

  try {
    await hermesApiAs<{ ok: boolean }>(owner, {
      body: { prompt_id: promptId, value },
      method: 'POST',
      path: '/api/plugins/local-run/prompts/answer'
    })
  } catch (error) {
    if (isNotFound(error)) {
      return
    }

    answeredPrompts.delete(promptId)

    throw error
  }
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
