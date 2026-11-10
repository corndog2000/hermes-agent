import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { type Translations, useI18n } from '@/i18n'
import { notifyError } from '@/store/notifications'
import {
  $browserDeps,
  $browserDepsChecking,
  $browserDepsProgress,
  $toolhostBridgeAvailable,
  $toolhostConfig,
  $toolhostStatus,
  checkBrowserDeps,
  connectToolhost,
  installBrowserDeps,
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
          <BrowserDepsSection />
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

const MB = 1024 * 1024

function megabytes(bytes: number): string {
  return `${Math.max(1, Math.round(bytes / MB)).toLocaleString()} MB`
}

/**
 * P4 first-run onboarding: what `browser_exec` still needs on this machine.
 * "Browser engine" is browser-harness — a core dependency of the very runtime
 * the ToolHost runs in, so it is only ever missing on a broken checkout; the
 * real gate is a PM Chromium (~170 MB download). Node is optional (reported,
 * installable, not required by browser_exec). The probe runs in the ToolHost's
 * own python via `python -m toolhost deps` (electron/browser-deps.ts).
 */
function BrowserDepsSection() {
  const { t } = useI18n()
  const c = t.settings.config
  const report = useStore($browserDeps)
  const checking = useStore($browserDepsChecking)
  const progress = useStore($browserDepsProgress)
  const [installing, setInstalling] = useState(false)
  const [includeNode, setIncludeNode] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!report && !checking) {
      checkBrowserDeps().catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : String(reason))
      })
    }
  }, [report, checking])

  const runInstall = async () => {
    setInstalling(true)
    setError(null)

    try {
      await installBrowserDeps(includeNode)
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      setInstalling(false)
    }
  }

  if (checking && !report) {
    return <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostBrowserChecking}</div>
  }

  if (!report) {
    return (
      <div className="grid gap-1.5">
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostBrowserTitle}</div>
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-error)">{error ?? c.toolhostBrowserUnknown}</div>
        <Button onClick={() => void checkBrowserDeps().catch(() => undefined)} size="sm" variant="outline">
          {c.toolhostBrowserRetry}
        </Button>
      </div>
    )
  }

  const missing = report.missing
  const lowDisk = report.free_bytes !== null && report.free_bytes < report.estimated_bytes

  if (report.ready && !installing) {
    return (
      <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
        {c.toolhostBrowserReady}
      </div>
    )
  }

  return (
    <div className="grid gap-1.5">
      <div className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.toolhostBrowserTitle}</div>
      <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
        {c.toolhostBrowserDesc}
      </div>
      {missing.length > 0 && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          {c.toolhostBrowserMissing(missing.join(', '))}
        </div>
      )}
      {report.free_bytes !== null && (
        <div className={`text-[length:var(--conversation-caption-font-size)] ${lowDisk ? 'text-(--ui-warning)' : 'text-(--ui-text-tertiary)'}`}>
          {c.toolhostBrowserDisk(megabytes(report.estimated_bytes), megabytes(report.free_bytes))}
        </div>
      )}
      {report.node === null && (
        <label className="flex items-center gap-2 text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          <input checked={includeNode} onChange={event => setIncludeNode(event.target.checked)} type="checkbox" />
          {c.toolhostBrowserWithNode}
        </label>
      )}
      {progress && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          {c.toolhostBrowserProgress(progress.package, progress.stage, progress.total > 0 ? Math.min(100, Math.round((progress.done / progress.total) * 100)) : 0)}
        </div>
      )}
      {error && <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-error)">{error}</div>}
      <Button disabled={installing || (missing.length === 0 && !(includeNode && report.node === null))} onClick={() => void runInstall()} size="sm" variant="outline">
        {installing ? c.toolhostBrowserInstalling : c.toolhostBrowserInstall}
      </Button>
    </div>
  )
}
