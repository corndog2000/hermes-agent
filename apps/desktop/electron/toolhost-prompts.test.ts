import { describe, expect, it } from 'vitest'

import { answerLine, createToolhostPromptBroker, MAX_OPEN_PROMPTS, parseChannelLine, type ToolhostPrompt } from './toolhost-prompts'

const NONCE = 'a'.repeat(32)

const line = (message: unknown, nonce = NONCE): string => `LOCALRUN1 ${nonce} ${JSON.stringify(message)}`

function broker() {
  const logs: string[] = []
  const written: string[] = []
  const raised: ToolhostPrompt[] = []
  const withdrawn: string[] = []
  const prompts = createToolhostPromptBroker({ log: message => logs.push(message), nonce: () => NONCE })

  prompts.onPrompt(prompt => raised.push(prompt))
  prompts.onWithdrawn(id => withdrawn.push(id))

  const session = prompts.open(text => written.push(text))

  return { logs, prompts, raised, session, withdrawn, written }
}

describe('parseChannelLine', () => {
  it('maps a prompt with only its string fields and the confirm session flag', () => {
    expect(
      parseChannelLine(
        line({
          data: { allow_session: true, description: 'Write a file', extra: 1, summary: 'notes.md', title: 7, tool: 'write_file' },
          id: 'c1',
          kind: 'confirm',
          t: 'prompt'
        }),
        NONCE
      )
    ).toEqual({
      prompt: { allowSession: true, description: 'Write a file', id: 'c1', kind: 'confirm', summary: 'notes.md', tool: 'write_file' },
      type: 'prompt'
    })
  })

  it('leaves ordinary output to the log', () => {
    expect(parseChannelLine('connected to gateway', NONCE)).toEqual({ type: 'log' })
  })

  it('ignores a channel line carrying another nonce or a malformed body', () => {
    expect(parseChannelLine(line({ data: {}, id: 'x', kind: 'secret', t: 'prompt' }, 'b'.repeat(32)), NONCE).type).toBe('ignored')
    expect(parseChannelLine(`LOCALRUN1 ${NONCE}`, NONCE).type).toBe('ignored')
    expect(parseChannelLine(`LOCALRUN1 ${NONCE} {not json`, NONCE).type).toBe('ignored')
    expect(parseChannelLine(line({ id: 'x', kind: 'shell', t: 'prompt' }), NONCE).type).toBe('ignored')
    expect(parseChannelLine(line({ kind: 'secret', t: 'prompt' }), NONCE).type).toBe('ignored')
  })

  it('reads a withdrawal', () => {
    expect(parseChannelLine(line({ id: 'p1', t: 'prompt_withdrawn' }), NONCE)).toEqual({ id: 'p1', type: 'withdrawn' })
  })
})

describe('createToolhostPromptBroker', () => {
  it('queues prompts, answers on the child stdin, and drops withdrawn ones', () => {
    const h = broker()

    expect(h.session.nonce).toBe(NONCE)
    expect(h.session.receive(line({ data: { title: 'Vault' }, id: 'p1', kind: 'secret', t: 'prompt' }))).toBe(true)
    expect(h.session.receive(line({ data: {}, id: 'p2', kind: 'consent', t: 'prompt' }))).toBe(true)
    expect(h.prompts.list().map(prompt => prompt.id)).toEqual(['p1', 'p2'])

    h.prompts.answer('p1', 'hunter2')
    expect(h.written).toEqual([answerLine('p1', 'hunter2')])
    expect(JSON.parse(h.written[0])).toEqual({ id: 'p1', t: 'answer', value: 'hunter2' })

    expect(h.session.receive(line({ id: 'p2', t: 'prompt_withdrawn' }))).toBe(true)
    expect(h.prompts.list()).toEqual([])
    expect(h.withdrawn).toEqual(['p1', 'p2'])
  })

  it('refuses an answer its kind does not accept', () => {
    const h = broker()

    h.session.receive(line({ data: { allow_session: false }, id: 'c1', kind: 'confirm', t: 'prompt' }))
    h.session.receive(line({ data: {}, id: 's1', kind: 'save_login', t: 'prompt' }))

    expect(() => h.prompts.answer('c1', 'session')).toThrow('invalid answer')
    expect(() => h.prompts.answer('c1', true)).toThrow('invalid answer')
    expect(() => h.prompts.answer('s1', { identifier: 'me' })).toThrow('invalid answer')
    expect(h.written).toEqual([])

    h.prompts.answer('c1', 'once')
    h.prompts.answer('s1', { identifier: 'me', password: 'pw' })
    expect(h.written).toHaveLength(2)
  })

  it('ignores foreign-nonce lines without raising anything', () => {
    const h = broker()

    expect(h.session.receive(line({ data: {}, id: 'evil', kind: 'secret', t: 'prompt' }, 'b'.repeat(32)))).toBe(true)
    expect(h.session.receive('plain output')).toBe(false)
    expect(h.raised).toEqual([])
    expect(h.logs).toEqual(['[toolhost] ignored a prompt-channel line (foreign nonce)'])
  })

  it('declines past the open-prompt cap instead of stacking modals', () => {
    const h = broker()

    for (let index = 0; index <= MAX_OPEN_PROMPTS; index++) {
      h.session.receive(line({ data: {}, id: `c${index}`, kind: 'confirm', t: 'prompt' }))
    }

    expect(h.prompts.list()).toHaveLength(MAX_OPEN_PROMPTS)
    expect(h.written).toEqual([answerLine(`c${MAX_OPEN_PROMPTS}`, 'deny')])
  })

  it('withdraws everything when the session closes or a new child opens', () => {
    const h = broker()

    h.session.receive(line({ data: {}, id: 'p1', kind: 'text', t: 'prompt' }))
    h.prompts.open(() => undefined)

    expect(h.withdrawn).toEqual(['p1'])
    expect(() => h.prompts.answer('p1', 'x')).toThrow('no longer open')
    // The closed session's late lines raise nothing.
    expect(h.session.receive(line({ data: {}, id: 'p9', kind: 'text', t: 'prompt' }))).toBe(true)
    expect(h.prompts.list()).toEqual([])
  })
})
