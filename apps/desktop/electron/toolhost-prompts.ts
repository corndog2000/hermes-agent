/**
 * toolhost-prompts.ts
 *
 * The local prompt channel between this machine's ToolHost child and the app.
 * Vault/2FA/save-login questions, dangerous-action consent and the per-device
 * `confirm` policy all park a tool call on a human answer; that question never
 * crosses the gateway. The child writes `LOCALRUN1 <nonce> <json>` lines on its
 * stdout (the nonce is random per spawn and reaches the child alone, through
 * LOCALRUN_PROMPT_NONCE), and the app answers with `{"t":"answer",...}` JSON
 * lines on its stdin.
 *
 * A broker holds the prompts of the current child. Each spawn opens a session;
 * the child's exit closes it, which withdraws every prompt it raised, so a
 * modal never outlives the process that would read its answer.
 *
 * Dependency-free (no electron import): toolhost-ipc.ts fans the broker's
 * events out to the windows.
 */

import { randomBytes } from 'node:crypto'

export type ToolhostPromptKind = 'confirm' | 'consent' | 'save_login' | 'secret' | 'text'

/** One open question, as the renderer sees it. */
export interface ToolhostPrompt {
  id: string
  kind: ToolhostPromptKind
  title?: string
  detail?: string
  description?: string
  placeholder?: string
  origin?: string
  label?: string
  /** consent: the redacted command or action awaiting approval. */
  command?: string
  /** confirm: the tool name and a one-line summary of the call. */
  tool?: string
  summary?: string
  /** confirm: whether "allow for this chat" may be offered. */
  allowSession?: boolean
}

export type ToolhostConfirmAnswer = 'deny' | 'once' | 'session'

export const CHANNEL_PREFIX = 'LOCALRUN1'

/** A misbehaving child must not stack modals without bound. */
export const MAX_OPEN_PROMPTS = 16

const KINDS: Record<ToolhostPromptKind, true> = { confirm: true, consent: true, save_login: true, secret: true, text: true }

/** Wire `data` key → prompt field. Only strings ride along; anything else is dropped. */
const TEXT_FIELDS: ReadonlyArray<readonly [string, keyof ToolhostPrompt]> = [
  ['title', 'title'],
  ['detail', 'detail'],
  ['description', 'description'],
  ['placeholder', 'placeholder'],
  ['origin', 'origin'],
  ['label', 'label'],
  ['command', 'command'],
  ['tool', 'tool'],
  ['summary', 'summary']
]

export type ChannelLine =
  | { type: 'log' }
  | { type: 'ignored'; reason: string }
  | { type: 'prompt'; prompt: ToolhostPrompt }
  | { type: 'withdrawn'; id: string }

const asRecord = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null

function promptFrom(message: Record<string, unknown>): ToolhostPrompt | null {
  const { id, kind } = message

  if (typeof id !== 'string' || !id || typeof kind !== 'string' || !(kind in KINDS)) {
    return null
  }

  const data = asRecord(message.data) ?? {}
  const prompt: ToolhostPrompt = { id, kind: kind as ToolhostPromptKind }

  for (const [wire, field] of TEXT_FIELDS) {
    if (typeof data[wire] === 'string') {
      ;(prompt as unknown as Record<string, unknown>)[field] = data[wire]
    }
  }

  if (kind === 'confirm') {
    prompt.allowSession = data.allow_session === true
  }

  return prompt
}

/** Classify one stdout line of the child. Anything without the channel prefix
 *  is ordinary output; a prefixed line with another nonce or a malformed body
 *  is ignored, never shown. */
export function parseChannelLine(line: string, nonce: string): ChannelLine {
  if (!line.startsWith(`${CHANNEL_PREFIX} `)) {
    return { type: 'log' }
  }

  const rest = line.slice(CHANNEL_PREFIX.length + 1)
  const space = rest.indexOf(' ')

  if (space < 0 || rest.slice(0, space) !== nonce) {
    return { reason: 'foreign nonce', type: 'ignored' }
  }

  let message: Record<string, unknown> | null

  try {
    message = asRecord(JSON.parse(rest.slice(space + 1)))
  } catch {
    message = null
  }

  if (message?.t === 'prompt_withdrawn' && typeof message.id === 'string') {
    return { id: message.id, type: 'withdrawn' }
  }

  const prompt = message?.t === 'prompt' ? promptFrom(message) : null

  return prompt ? { prompt, type: 'prompt' } : { reason: 'malformed message', type: 'ignored' }
}

/** One answer as the child reads it on stdin. */
export const answerLine = (id: string, value: unknown): string => `${JSON.stringify({ id, t: 'answer', value })}\n`

/** The answer that refuses a prompt of this kind (the fail-closed value). */
export function declineValue(kind: ToolhostPromptKind): unknown {
  switch (kind) {
    case 'confirm':
      return 'deny'

    case 'consent':
      return false

    case 'save_login':
      return null

    default:
      return ''
  }
}

function validAnswer(prompt: ToolhostPrompt, value: unknown): boolean {
  switch (prompt.kind) {
    case 'confirm':
      return value === 'once' || value === 'deny' || (value === 'session' && prompt.allowSession === true)

    case 'consent':
      return typeof value === 'boolean'
    case 'save_login': {
      const login = asRecord(value)

      return value === null || (typeof login?.identifier === 'string' && typeof login.password === 'string')
    }

    default:
      return typeof value === 'string'
  }
}

/** One spawn's end of the channel. */
export interface ToolhostPromptSession {
  /** Handed to the child as LOCALRUN_PROMPT_NONCE. */
  nonce: string
  /** Feed one stdout line; true when it belonged to the channel (never log it). */
  receive: (line: string) => boolean
  /** The child is gone: withdraw everything it raised. */
  close: () => void
}

export interface ToolhostPromptBroker {
  list: () => ToolhostPrompt[]
  /** Write the answer to the child that asked. Throws on an unknown prompt or
   *  a value its kind does not accept. */
  answer: (id: string, value: unknown) => void
  onPrompt: (listener: (prompt: ToolhostPrompt) => void) => () => void
  onWithdrawn: (listener: (id: string) => void) => () => void
  /** A new child: closes the previous session first. */
  open: (write: (line: string) => void) => ToolhostPromptSession
}

export function createToolhostPromptBroker(deps: { log: (message: string) => void; nonce?: () => string }): ToolhostPromptBroker {
  const makeNonce = deps.nonce ?? (() => randomBytes(16).toString('hex'))
  const open = new Map<string, ToolhostPrompt>()
  const promptListeners = new Set<(prompt: ToolhostPrompt) => void>()
  const withdrawnListeners = new Set<(id: string) => void>()
  let current: { close: () => void; write: (line: string) => void } | null = null

  const withdraw = (id: string): void => {
    if (open.delete(id)) {
      for (const listener of withdrawnListeners) {
        listener(id)
      }
    }
  }

  const raise = (write: (line: string) => void, prompt: ToolhostPrompt): void => {
    if (open.has(prompt.id)) {
      return
    }

    if (open.size >= MAX_OPEN_PROMPTS) {
      deps.log(`[toolhost] declined a ${prompt.kind} prompt: ${MAX_OPEN_PROMPTS} already open`)
      write(answerLine(prompt.id, declineValue(prompt.kind)))

      return
    }

    open.set(prompt.id, prompt)

    for (const listener of promptListeners) {
      listener(prompt)
    }
  }

  return {
    answer: (id, value) => {
      const prompt = open.get(id)

      if (!prompt || !current) {
        throw new Error('toolhost prompt is no longer open')
      }

      if (!validAnswer(prompt, value)) {
        throw new Error(`invalid answer for a ${prompt.kind} prompt`)
      }

      current.write(answerLine(id, value))
      withdraw(id)
    },
    list: () => [...open.values()],
    onPrompt: listener => {
      promptListeners.add(listener)

      return () => promptListeners.delete(listener)
    },
    onWithdrawn: listener => {
      withdrawnListeners.add(listener)

      return () => withdrawnListeners.delete(listener)
    },
    open: write => {
      current?.close()

      const nonce = makeNonce()
      let closed = false

      const session: ToolhostPromptSession = {
        close: () => {
          if (closed) {
            return
          }

          closed = true

          if (current === entry) {
            current = null
          }

          for (const id of [...open.keys()]) {
            withdraw(id)
          }
        },
        nonce,
        receive: line => {
          const parsed = parseChannelLine(line, nonce)

          if (parsed.type === 'log') {
            return false
          }

          if (closed) {
            return true
          }

          if (parsed.type === 'ignored') {
            deps.log(`[toolhost] ignored a prompt-channel line (${parsed.reason})`)
          } else if (parsed.type === 'withdrawn') {
            withdraw(parsed.id)
          } else {
            raise(write, parsed.prompt)
          }

          return true
        }
      }

      const entry = { close: session.close, write }

      current = entry

      return session
    }
  }
}
