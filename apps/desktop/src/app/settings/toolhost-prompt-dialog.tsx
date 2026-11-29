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
import { LogView } from '@/components/ui/log-view'
import { useI18n } from '@/i18n'
import { notifyError } from '@/store/notifications'
import { $toolhostBridgeAvailable, $toolhostPrompts, answerToolhostPrompt } from '@/store/toolhost'
import { isAuxiliaryWindow } from '@/store/windows'

import type { ToolhostPrompt } from '../../../electron/toolhost-prompts'

// Esc, ✕ and Cancel all decline: consent answers false, every other kind null.
const declineValue = (prompt: ToolhostPrompt) => (prompt.kind === 'consent' ? false : null)

/**
 * Device prompts: while a tool call runs on THIS machine, the agent may need
 * something only the human can give — a password-manager master password, a 2FA
 * code, a login to save, or approval of a dangerous command / computer-use action
 * / card fill. The ToolHost parks the call and asks through the gateway; the
 * renderer store polls the gateway's queue (main only supplies this machine's
 * device id). One modal at a time (the agent's call is parked anyway); the secret
 * fields post straight to the gateway and never land in the conversation.
 *
 * The modal opens from a background poll, so it never moves focus into a field:
 * focus lands on the dialog itself, keystrokes meant for the composer go nowhere,
 * and a stray Enter cannot submit a half-typed secret.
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
    <Dialog
      onOpenChange={open => {
        if (!open && !busy) {
          void answer(prompt, declineValue(prompt))
        }
      }}
      open
    >
      <DialogContent
        aria-describedby="toolhost-prompt-detail"
        onInteractOutside={event => event.preventDefault()}
        onOpenAutoFocus={event => {
          event.preventDefault()
          ;(event.currentTarget as HTMLElement | null)?.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle className="whitespace-pre-wrap [overflow-wrap:anywhere]">{prompt.title ?? c.fallbackTitle}</DialogTitle>
          <DialogDescription
            className="max-h-60 overflow-y-auto whitespace-pre-wrap [overflow-wrap:anywhere]"
            id="toolhost-prompt-detail"
          >
            {prompt.detail ?? prompt.description ?? ''}
          </DialogDescription>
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

    // The store removes the row optimistically and stays silent when the wait is
    // already gone (the device side fails closed on its own). Anything else —
    // device offline, send failed, network — is said out loud.
    try {
      await answerToolhostPrompt(row.prompt_id, value)
    } catch (error) {
      setBusy(false)
      notifyError(error, c.answerFailed)
    }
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
    <Button disabled={busy} onClick={() => onAnswer(declineValue(prompt))} size="sm" type="button" variant="outline">
      {t.common.cancel}
    </Button>
  )

  if (prompt.kind === 'consent') {
    // The command being approved is shown whole (wrapped, scrollable, mono):
    // approving something the dialog clipped is not consent.
    return (
      <>
        {prompt.command && <LogView className="max-h-48 text-foreground">{prompt.command}</LogView>}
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
      <form
        className="grid gap-2"
        onSubmit={event => {
          event.preventDefault()

          if (password) {
            onAnswer({ identifier, password })
          }
        }}
      >
        <label className="grid gap-1.5">
          <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.identifier}</span>
          <Input
            disabled={busy}
            onChange={event => setIdentifier(event.target.value)}
            placeholder={prompt.origin ?? ''}
            value={identifier}
          />
        </label>
        <label className="grid gap-1.5">
          <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.password}</span>
          <Input disabled={busy} onChange={event => setPassword(event.target.value)} type="password" value={password} />
        </label>
        <DialogFooter>
          {decline}
          <Button disabled={busy || !password} size="sm" type="submit">
            {c.saveAndFill}
          </Button>
        </DialogFooter>
      </form>
    )
  }

  // secret | text: one bounded field; Enter submits, nothing is persisted.
  return (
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
  )
}
