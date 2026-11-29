import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { notifyError } from '@/store/notifications'
import { $toolhostPrompts, answerToolhostPrompt } from '@/store/toolhost'

import type { ToolhostPrompt } from '../../../electron/toolhost-prompts'

import { ToolhostPromptDialog } from './toolhost-prompt-dialog'

vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: vi.fn() }))

vi.mock('@/store/toolhost', async () => {
  const { atom } = await import('nanostores')

  return {
    $toolhostBridgeAvailable: atom(true),
    $toolhostPrompts: atom<ToolhostPrompt[]>([]),
    answerToolhostPrompt: vi.fn(async () => undefined)
  }
})

const answer = vi.mocked(answerToolhostPrompt)

const prompt = (promptId: string, kind: ToolhostPrompt['kind'], extra: Partial<ToolhostPrompt> = {}): ToolhostPrompt => ({
  age_secs: 0,
  device_id: 'dev-a',
  kind,
  prompt_id: promptId,
  title: `Prompt ${promptId}`,
  ...extra
})

function show(...rows: ToolhostPrompt[]) {
  act(() => $toolhostPrompts.set(rows))
}

afterEach(() => {
  cleanup()
  $toolhostPrompts.set([])
  answer.mockReset()
  vi.mocked(notifyError).mockClear()
})

describe('ToolhostPromptDialog', () => {
  it('Esc declines a consent prompt with false', async () => {
    render(<ToolhostPromptDialog />)
    show(prompt('c1', 'consent', { command: 'rm -rf /tmp/x', description: 'recursive delete' }))

    expect(screen.getByText('rm -rf /tmp/x')).toBeTruthy()
    fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' })

    await waitFor(() => expect(answer).toHaveBeenCalledWith('c1', false))
  })

  it('the close button declines a secret prompt with null', async () => {
    render(<ToolhostPromptDialog />)
    show(prompt('s1', 'secret'))

    fireEvent.click(await screen.findByRole('button', { name: 'Close' }))

    await waitFor(() => expect(answer).toHaveBeenCalledWith('s1', null))
  })

  it('opening from a poll does not focus the field, and typed secrets do not carry to the next prompt', async () => {
    render(<ToolhostPromptDialog />)
    show(prompt('s1', 'secret', { placeholder: 'Master password' }))

    const field = await screen.findByPlaceholderText('Master password')

    expect(field.ownerDocument.activeElement).not.toBe(field)

    fireEvent.change(field, { target: { value: 'hunter2' } })
    show(prompt('s2', 'secret', { placeholder: 'Master password' }))

    await waitFor(() => expect(screen.getByText('Prompt s2')).toBeTruthy())
    expect((screen.getByPlaceholderText('Master password') as HTMLInputElement).value).toBe('')
  })

  it('says so when the gateway refuses the answer', async () => {
    const refused = new Error('410: {"detail":"device is offline"}')
    answer.mockRejectedValueOnce(refused)
    render(<ToolhostPromptDialog />)
    show(prompt('c1', 'consent'))

    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))

    await waitFor(() => expect(notifyError).toHaveBeenCalledWith(refused, 'Could not send your answer to the gateway'))
  })
})
