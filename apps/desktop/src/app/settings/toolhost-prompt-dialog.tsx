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

// Esc, ✕ and Cancel/Deny all decline, in each kind's own declining value (the local channel contract).
const DECLINE: Record<ToolhostPrompt['kind'], unknown> = {
  confirm: 'deny',
  consent: false,
  save_login: null,
  secret: '',
  text: ''
}

/**
 * Device prompts: while a tool call runs on THIS machine, the agent may need
 * something only the human can give — a password-manager master password, a 2FA
 * code, a login to save, approval of a dangerous command / computer-use action
 * / card fill, or confirmation of a tool call under this device's confirm policy.
 * The ToolHost parks the call and asks Electron main over its local channel;
 * answers go back the same way and never reach any gateway or the conversation.
 * One modal at a time (the agent's call is parked anyway).
 *
 * The modal opens from a background event, so it never moves focus into a field:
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
  }, [prompt?.id])

  if (!bridgeAvailable || !prompt || isAuxiliaryWindow()) {
    return null
  }

  return (
    <Dialog
      onOpenChange={open => {
        if (!open && !busy) {
          void answer(prompt, DECLINE[prompt.kind])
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
          key={prompt.id}
          onAnswer={value => void answer(prompt, value)}
          prompt={prompt}
          t={t}
        />
      </DialogContent>
    </Dialog>
  )

  async function answer(row: ToolhostPrompt, value: unknown): Promise<void> {
    setBusy(true)

    // The store removes the row at once; a failed hand-off to main is said out loud
    // (the ToolHost then fails the prompt closed on its own timeout).
    try {
      await answerToolhostPrompt(row.id, value)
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
    <Button disabled={busy} onClick={() => onAnswer(DECLINE[prompt.kind])} size="sm" type="button" variant="outline">
      {t.common.cancel}
    </Button>
  )

  if (prompt.kind === 'confirm') {
    return (
      <>
        {prompt.summary && <LogView className="max-h-48 text-foreground">{prompt.summary}</LogView>}
        <DialogFooter>
          <Button disabled={busy} onClick={() => onAnswer('deny')} size="sm" type="button" variant="outline">
            {c.deny}
          </Button>
          {prompt.allowSession && (
            <Button disabled={busy} onClick={() => onAnswer('session')} size="sm" type="button" variant="outline">
              {c.allowSession}
            </Button>
          )}
          <Button disabled={busy} onClick={() => onAnswer('once')} size="sm" type="button">
            {c.allowOnce}
          </Button>
        </DialogFooter>
      </>
    )
  }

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
