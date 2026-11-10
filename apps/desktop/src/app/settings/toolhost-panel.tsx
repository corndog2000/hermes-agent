import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState } from 'react'

import { Input } from '@/components/ui/input'
import { type Translations, useI18n } from '@/i18n'
import { notifyError } from '@/store/notifications'
import {
  $toolhostBridgeAvailable,
  $toolhostConfig,
  $toolhostStatus,
  connectToolhost,
  setToolhostConfig,
  setToolhostEnabled
} from '@/store/toolhost'

import type { ToolhostStatus } from '../../../electron/toolhost-supervisor'

import { ToggleRow } from './primitives'

// Settings → Tools: the machine's ToolHost. Electron owns the child process
// (electron/toolhost-supervisor.ts); this pane only drives it over the bridge.
export function ToolhostPanel() {
  const { t } = useI18n()
  const c = t.settings.config
  const bridgeAvailable = useStore($toolhostBridgeAvailable)
  const status = useStore($toolhostStatus)
  const config = useStore($toolhostConfig)
  const [saving, setSaving] = useState(false)
  const revision = useRef(0)

  useEffect(() => {
    connectToolhost()
  }, [])

  if (!bridgeAvailable) {
    return null
  }

  const saveEnabled = async (enabled: boolean) => {
    const version = ++revision.current
    setSaving(true)

    try {
      const next = await setToolhostEnabled(enabled)

      if (revision.current === version && next) {
        $toolhostStatus.set(next)
      }
    } catch (error) {
      notifyError(error, c.autosaveFailed)
    } finally {
      setSaving(false)
    }
  }

  const saveField = async (patch: { token?: string; wsUrl?: string }) => {
    const version = ++revision.current

    try {
      const next = await setToolhostConfig(patch)

      if (revision.current === version) {
        $toolhostConfig.set(next)
      }
    } catch (error) {
      notifyError(error, c.autosaveFailed)
    }
  }

  const unconfigured = status?.state === 'unconfigured'

  return (
    <>
      <ToggleRow
        checked={status?.enabled ?? false}
        description={unconfigured ? c.toolhostUnconfigured : c.toolhostDesc}
        disabled={!status || saving}
        label={c.toolhostTitle}
        onChange={enabled => void saveEnabled(enabled)}
      />
      {status?.enabled && (
        <div className="grid gap-2 pb-3">
          <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
            {toolhostStatusLine(t, status)}
          </div>
          <label className="grid gap-1.5">
            <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">
              {c.toolhostWsUrlLabel}
            </span>
            <ToolhostField
              onCommit={wsUrl => void saveField({ wsUrl })}
              placeholder="wss://gateway.example/api/plugins/local-run/ws"
              seed={config?.wsUrl ?? ''}
            />
          </label>
          <label className="grid gap-1.5">
            <span className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">
              {c.toolhostTokenLabel}
            </span>
            <ToolhostField
              onCommit={token => void saveField({ token })}
              placeholder={c.toolhostTokenPlaceholder}
              seed={config?.token ?? ''}
              type="password"
            />
          </label>
        </div>
      )}
    </>
  )
}

/** Save-on-blur text field seeded from the store; re-seeds when the store value
 *  changes underneath (another window wrote it). */
function ToolhostField({
  onCommit,
  placeholder,
  seed,
  type = 'text'
}: {
  onCommit: (value: string) => void
  placeholder?: string
  seed: string
  type?: 'password' | 'text'
}) {
  const [value, setValue] = useState(seed)
  const lastSeed = useRef(seed)

  if (seed !== lastSeed.current) {
    lastSeed.current = seed
    setValue(seed)
  }

  return (
    <Input
      onBlur={() => {
        if (value !== seed) {
          onCommit(value)
        }
      }}
      onChange={event => setValue(event.target.value)}
      placeholder={placeholder}
      type={type}
      value={value}
    />
  )
}

function toolhostStatusLine(t: Translations, status: ToolhostStatus): string {
  const c = t.settings.config

  switch (status.state) {
    case 'running':
      return c.toolhostStateRunning(status.pid ?? 0)

    case 'starting':
      return c.toolhostStateStarting

    case 'backoff':
      return c.toolhostStateBackoff(status.attempts, status.lastError ?? '')

    case 'unconfigured':
      return c.toolhostUnconfigured

    default:
      return c.toolhostStateStopped
  }
}
