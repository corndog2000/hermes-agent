import { useStore } from '@nanostores/react'
import { useEffect } from 'react'

import type { StatusbarItem } from '@/app/shell/statusbar-controls'
import { useI18n } from '@/i18n'
import { $statusbarHiddenIds } from '@/store/statusbar-prefs'
import { $toolhostStatus, connectToolhost } from '@/store/toolhost'

// The ToolHost dot in the bottom bar: green while the `python -m toolhost`
// child runs, amber while it backs off between restarts, gray while stopped.
// Absent (bar AND customize menu) while the feature is disabled — the toggle
// lives in Settings → Tools, and a dot for a feature that is off is noise.
const DOT_CLASSES: Record<string, string> = {
  backoff: 'bg-amber-500',
  running: 'bg-green-500',
  starting: 'bg-amber-500',
  stopped: 'bg-zinc-400 dark:bg-zinc-500',
  unconfigured: 'bg-zinc-400 dark:bg-zinc-500'
}

function ToolhostDot({ state }: { state: string }) {
  return (
    <span
      className={`size-2 shrink-0 rounded-full ${DOT_CLASSES[state] ?? DOT_CLASSES.stopped}`}
      data-toolhost-state={state}
    />
  )
}

export function useToolhostStatusbarItem(): StatusbarItem {
  const { t } = useI18n()
  const c = t.shell.statusbar.toolhost
  const status = useStore($toolhostStatus)
  const hiddenIds = useStore($statusbarHiddenIds)

  useEffect(() => {
    connectToolhost()
  }, [])

  const enabled = status?.enabled === true

  if (!enabled) {
    return { hidden: true, id: 'toolhost' }
  }

  const state = status?.state ?? 'stopped'
  // The chip only renders while enabled; 'disabled' can only be observed in
  // the moment between the toggle landing and the status push — read it as
  // stopped rather than inventing copy for an invisible dot.
  const parts = [c[state === 'disabled' ? 'stopped' : state]]

  if ((state === 'running' || state === 'starting') && status?.pid) {
    parts.push(c.pid(status.pid))
  }

  if (state === 'backoff' && status && status.attempts > 1) {
    parts.push(c.attempt(status.attempts))
  }

  if (state === 'backoff' && status?.lastError) {
    parts.push(status.lastError)
  }

  return {
    hidden: hiddenIds.includes('toolhost'),
    icon: <ToolhostDot state={state} />,
    id: 'toolhost',
    // A dot chip: no text label on the bar, the tooltip carries the sentence.
    title: parts.join(' · '),
    toggleLabel: c.toggle,
    variant: 'text'
  }
}
