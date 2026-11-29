import { describe, expect, it } from 'vitest'

import { filterOwnPrompts, type ToolhostPrompt } from './toolhost-prompts'

const PROMPT = {
  age_secs: 1,
  device_id: 'dev-mine',
  kind: 'secret',
  prompt_id: 'p-1',
  title: 'Unlock 1Password'
}

describe('filterOwnPrompts', () => {
  it('keeps only this device\'s well-formed prompts', () => {
    const rows = [
      PROMPT,
      { ...PROMPT, device_id: 'dev-other', prompt_id: 'p-2' },
      { ...PROMPT, kind: 'mystery', prompt_id: 'p-3' },
      { kind: 'text' }, // no prompt_id
      null,
      'nonsense'
    ]

    expect(filterOwnPrompts(rows, 'dev-mine')).toEqual([PROMPT])
  })

  it('shows nothing when this machine has no device id yet: another laptop\'s prompt is not ours', () => {
    const rows = [PROMPT, { ...PROMPT, device_id: 'dev-other', prompt_id: 'p-2' }]
    expect(filterOwnPrompts(rows, null)).toEqual([])
  })

  it('accepts every prompt kind and rejects a non-array body', () => {
    const rows = (['consent', 'save_login', 'secret', 'text'] as const).map((kind, i) => ({ ...PROMPT, kind, prompt_id: `p-${i}` }))
    expect(filterOwnPrompts(rows, 'dev-mine')).toHaveLength(4)
    expect(filterOwnPrompts(undefined, 'dev-mine')).toEqual([])
    expect(filterOwnPrompts({ prompts: [] }, 'dev-mine')).toEqual([])
  })

  it('keeps the full row payload the modal renders', () => {
    const row: ToolhostPrompt = {
      age_secs: 3,
      description: 'The card never enters the conversation',
      device_id: 'dev-mine',
      kind: 'consent',
      placeholder: '123456',
      prompt_id: 'p-9',
      title: 'Fill payment card?',
      timeout_secs: 180
    }

    expect(filterOwnPrompts([row], 'dev-mine')).toEqual([row])
  })
})
