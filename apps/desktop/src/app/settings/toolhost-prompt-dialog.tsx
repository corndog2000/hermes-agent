import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import { $toolhostBridgeAvailable, $toolhostPrompts, answerToolhostPrompt } from '@/store/toolhost'
import { isAuxiliaryWindow } from '@/store/windows'

import type { ToolhostPrompt } from '../../../electron/toolhost-prompts'

/**
 * P4 vault prompts: while a browser tool call runs on THIS machine, the agent may
 * need something only the human can give — a password-manager master password, a
 * 2FA code, a login to save, consent before a card is typed into a checkout. The
 * ToolHost parks the call and asks through the gateway; main polls it and pushes
 * the queue here. One modal at a time (the agent's call is parked anyway); the
 * secret fields post straight to the gateway and never land in the conversation.
 */
export function ToolhostPromptDialog() {
  const { t } = useI18n()
  const c = t.settings.toolhostPrompt
  const bridgeAvailable = useStore($toolhostBridgeAvailable)
  const prompts = useStore($toolhostPrompts)
  const prompt = prompts[0]
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    setBusy(false)
  }, [prompt?.prompt_id])

  if (!bridgeAvailable || !prompt || isAuxiliaryWindow()) {
    return null
  }

  return (
    <Dialog open>
      <DialogContent aria-describedby="toolhost-prompt-detail" onInteractOutside={event => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle>{prompt.title ?? c.fallbackTitle}</DialogTitle>
          <DialogDescription id="toolhost-prompt-detail">{prompt.detail ?? prompt.description ?? ''}</DialogDescription>
        </DialogHeader>
        <PromptBody
          busy={busy}
          c={c}
          key={prompt.prompt_id}
          onAnswer={value => void answer(prompt, value)}
          prompt={prompt}
          t={t}
        />
      </DialogContent>
    </Dialog>
  )

  async function answer(row: ToolhostPrompt, value: unknown): Promise<void> {
    setBusy(true)
    // The store removes the row optimistically; a refused answer (expired wait)
    // simply does not come back, and the device-side prompt fails closed on its own.
    await answerToolhostPrompt(row.prompt_id, value)
  }
}

type PromptStrings = ReturnType<typeof useI18n>['t']['settings']['toolhostPrompt']

function PromptBody({
  busy,
  c,
  onAnswer,
  prompt,
  t
}: {
  busy: boolean
  c: PromptStrings
  onAnswer: (value: unknown) => void
  prompt: ToolhostPrompt
  t: ReturnType<typeof useI18n>['t']
}) {
  const [value, setValue] = useState('')
  const [identifier, setIdentifier] = useState('')
  const [password, setPassword] = useState('')

  const decline = (
    <Button disabled={busy} onClick={() => onAnswer(prompt.kind === 'consent' ? false : null)} size="sm" variant="outline">
      {t.common.cancel}
    </Button>
  )

  if (prompt.kind === 'consent') {
    return (
      <>
        <DialogFooter>
          {decline}
          <Button disabled={busy} onClick={() => onAnswer(true)} size="sm">
            {c.approve}
          </Button>
        </DialogFooter>
      </>
    )
  }

  if (prompt.kind === 'save_login') {
    return (
      <>
        <div className="grid gap-2">
          <label className="grid gap-1.5">
            <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.identifier}</span>
            <Input onChange={event => setIdentifier(event.target.value)} placeholder={prompt.origin ?? ''} value={identifier} />
          </label>
          <label className="grid gap-1.5">
            <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.password}</span>
            <Input onChange={event => setPassword(event.target.value)} type="password" value={password} />
          </label>
        </div>
        <DialogFooter>
          {decline}
          <Button disabled={busy || !password} onClick={() => onAnswer({ identifier, password })} size="sm">
            {c.saveAndFill}
          </Button>
        </DialogFooter>
      </>
    )
  }

  // secret | text: one bounded field; Enter submits, nothing is persisted.
  return (
    <>
      <form
        className="grid gap-2"
        onSubmit={event => {
          event.preventDefault()

          if (value) {
            onAnswer(value)
          }
        }}
      >
        <Input
          autoFocus
          disabled={busy}
          onChange={event => setValue(event.target.value)}
          placeholder={prompt.placeholder ?? ''}
          type={prompt.kind === 'secret' ? 'password' : 'text'}
          value={value}
        />
        <DialogFooter>
          {decline}
          <Button disabled={busy || !value} size="sm" type="submit">
            {prompt.kind === 'secret' ? c.unlock : c.submitCode}
          </Button>
        </DialogFooter>
      </form>
    </>
  )
}
