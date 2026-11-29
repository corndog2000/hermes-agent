/**
 * toolhost-prompts.ts (P4)
 *
 * Types + pure logic for the device-side vault prompts: while a browser tool call
 * runs on this machine, the ToolHost may park it on a human question (vault master
 * password, 2FA code, login to save, payment-card consent). The question leaves as
 * an `event`/`prompt_request` frame; the gateway holds it at
 * `/api/plugins/local-run/prompts` until the Desktop pane answers via
 * `POST /prompts/answer`.
 *
 * The pane polls that REST surface through the app's own plugin door
 * (`pluginRest` — same auth/profile scope as every other plugin call) and filters
 * here: the shared bearer means one gateway token sees every paired laptop, but
 * only prompts raised by THIS machine's toolhost (its persisted device id) belong
 * in this window's modal.
 */

export type ToolhostPromptKind = 'consent' | 'save_login' | 'secret' | 'text'

export interface ToolhostPrompt {
  prompt_id: string
  device_id: string
  kind: ToolhostPromptKind
  age_secs: number
  title?: string
  detail?: string
  placeholder?: string
  origin?: string
  label?: string
  message?: string
  description?: string
  /** consent: the redacted command or action awaiting approval. */
  command?: string
  timeout_secs?: number
}

const KINDS: Record<ToolhostPromptKind, true> = { consent: true, save_login: true, secret: true, text: true }

function isPrompt(row: unknown): row is ToolhostPrompt {
  if (typeof row !== 'object' || row === null) {
    return false
  }

  const value = row as Partial<ToolhostPrompt>

  return typeof value.prompt_id === 'string' && typeof value.kind === 'string' && value.kind in KINDS
}

/** The gateway rows this machine raised, as valid prompts. With no device id
 *  yet (the toolhost has never said hello) nothing here is this machine's: the
 *  shared bearer sees every device's prompts, and answering another laptop's
 *  vault or consent question from this window would be wrong. */
export function filterOwnPrompts(rows: unknown, deviceId: string | null): ToolhostPrompt[] {
  if (!Array.isArray(rows) || deviceId === null) {
    return []
  }

  return rows.filter(row => isPrompt(row) && row.device_id === deviceId)
}
