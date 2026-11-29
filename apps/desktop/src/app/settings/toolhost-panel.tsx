import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { ErrorBanner } from '@/components/ui/error-state'
import { Input } from '@/components/ui/input'
import { LogView } from '@/components/ui/log-view'
import { type Translations, useI18n } from '@/i18n'
import { notifyError } from '@/store/notifications'
import {
  $browserDeps,
  $browserDepsChecking,
  $browserDepsProgress,
  $computerUse,
  $computerUseChecking,
  $computerUseEvent,
  $computerUseGrantLines,
  $toolhostBridgeAvailable,
  $toolhostConfig,
  $toolhostStatus,
  checkBrowserDeps,
  checkComputerUse,
  connectToolhost,
  grantComputerUse,
  installBrowserDeps,
  installComputerUse,
  setToolhostConfig,
  setToolhostEnabled
} from '@/store/toolhost'

import type { ComputerUseCheck, ComputerUseEvent, ComputerUseReport } from '../../../electron/toolhost-computer-use'
import type { ToolhostConfigPatch } from '../../../electron/toolhost-config'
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

  useEffect(() => {
    connectToolhost()
  }, [])

  if (!bridgeAvailable) {
    return null
  }

  const saveEnabled = async (enabled: boolean) => {
    setSaving(true)

    try {
      await setToolhostEnabled(enabled)
    } catch (error) {
      notifyError(error, c.autosaveFailed)
    } finally {
      setSaving(false)
    }
  }

  const saveField = async (patch: ToolhostConfigPatch) => {
    try {
      await setToolhostConfig(patch)
    } catch (error) {
      notifyError(error, c.autosaveFailed)
    }
  }

  const unconfigured = status?.state === 'unconfigured'
  const tokenSet = config?.tokenSet === true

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
          <ComputerUseSection />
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
            <ToolhostTokenField
              onCommit={token => void saveField({ token })}
              placeholder={tokenSet ? c.toolhostTokenReplacePlaceholder : c.toolhostTokenPlaceholder}
            />
          </label>
          <div className="flex items-center gap-2 text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
            {tokenSet ? c.toolhostTokenSet : c.toolhostTokenUnset}
            {tokenSet && (
              <Button onClick={() => void saveField({ token: '' })} size="sm" variant="outline">
                {c.toolhostTokenClear}
              </Button>
            )}
          </div>
        </div>
      )}
    </>
  )
}

function reasonText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason)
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

/** The token is write-only: main never shares it with the renderer, so the
 *  field starts empty and a non-empty entry replaces the stored token on blur. */
function ToolhostTokenField({ onCommit, placeholder }: { onCommit: (token: string) => void; placeholder: string }) {
  const [value, setValue] = useState('')

  return (
    <Input
      autoComplete="off"
      onBlur={() => {
        if (value) {
          onCommit(value)
          setValue('')
        }
      }}
      onChange={event => setValue(event.target.value)}
      placeholder={placeholder}
      type="password"
      value={value}
    />
  )
}

function toolhostStatusLine(t: Translations, status: ToolhostStatus): string {
  const c = t.settings.config

  switch (status.state) {
    case 'running':
      return c.toolhostStateRunning(status.pid)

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

  // One automatic probe per mount, read from the atoms at mount: a failed probe
  // leaves the report null, and re-probing on every `checking` flip would spin.
  // Retry stays manual.
  useEffect(() => {
    if (!$browserDeps.get() && !$browserDepsChecking.get()) {
      checkBrowserDeps().catch((reason: unknown) => setError(reasonText(reason)))
    }
  }, [])

  const retry = () => {
    setError(null)
    checkBrowserDeps().catch((reason: unknown) => setError(reasonText(reason)))
  }

  const runInstall = async () => {
    setInstalling(true)
    setError(null)

    try {
      await installBrowserDeps(includeNode)
    } catch (reason: unknown) {
      setError(reasonText(reason))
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
        <ErrorBanner>{error ?? c.toolhostBrowserUnknown}</ErrorBanner>
        <Button onClick={retry} size="sm" variant="outline">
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
          <Checkbox checked={includeNode} onCheckedChange={checked => setIncludeNode(checked === true)} />
          {c.toolhostBrowserWithNode}
        </label>
      )}
      {progress && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          {c.toolhostBrowserProgress(progress.package, progress.stage, progress.total > 0 ? Math.min(100, Math.round((progress.done / progress.total) * 100)) : 0)}
        </div>
      )}
      {error && <ErrorBanner>{error}</ErrorBanner>}
      <Button disabled={installing || (missing.length === 0 && !(includeNode && report.node === null))} onClick={() => void runInstall()} size="sm" variant="outline">
        {installing ? c.toolhostBrowserInstalling : c.toolhostBrowserInstall}
      </Button>
    </div>
  )
}

/**
 * P5 Computer-Use onboarding: what `computer_use` still needs on this machine.
 * The gate is the pinned cua-driver binary (~150 MB via pm); on macOS the TCC
 * grants (Accessibility + Screen Recording) are the second gate and the driver
 * itself raises the system dialog via `permissions grant`; on Linux a plain
 * Wayland session gets the plan's detect+warn. The probe runs in the ToolHost's
 * own python via `python -m toolhost computer-use` (electron/toolhost-computer-use.ts).
 */
function ComputerUseSection() {
  const { t } = useI18n()
  const c = t.settings.config
  const report = useStore($computerUse)
  const checking = useStore($computerUseChecking)
  const liveEvent = useStore($computerUseEvent)
  const grantLines = useStore($computerUseGrantLines)
  const [busy, setBusy] = useState<'grant' | 'install' | null>(null)
  const [error, setError] = useState<string | null>(null)

  // One automatic probe per mount (see BrowserDepsSection).
  useEffect(() => {
    if (!$computerUse.get() && !$computerUseChecking.get()) {
      checkComputerUse().catch((reason: unknown) => setError(reasonText(reason)))
    }
  }, [])

  const recheck = () => {
    setError(null)
    checkComputerUse().catch((reason: unknown) => setError(reasonText(reason)))
  }

  const run = async (op: 'grant' | 'install') => {
    setBusy(op)
    setError(null)

    try {
      if (op === 'grant') {
        await grantComputerUse()
      } else {
        await installComputerUse()
      }
    } catch (reason: unknown) {
      setError(reasonText(reason))
    } finally {
      setBusy(null)
    }
  }

  if (checking && !report) {
    return <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuChecking}</div>
  }

  if (!report) {
    return (
      <div className="grid gap-1.5">
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuTitle}</div>
        <ErrorBanner>{error ?? c.toolhostCuUnknown}</ErrorBanner>
        <Button onClick={recheck} size="sm" variant="outline">
          {c.toolhostCuRetry}
        </Button>
      </div>
    )
  }

  const gates = computerUseGates(report)

  if (report.ready === true && !gates.waylandWarn) {
    return (
      <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
        {c.toolhostCuReady}
      </div>
    )
  }

  return (
    <div className="grid gap-1.5">
      <div className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.toolhostCuTitle}</div>
      {!report.platform_supported && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-warning)">{c.toolhostCuNotSupported}</div>
      )}
      {gates.needsInstall && <ComputerUseInstall busy={busy} gates={gates} liveEvent={liveEvent} onRun={run} report={report} />}
      {!gates.needsInstall && report.ready !== true && (
        <>
          <ComputerUseGrants busy={busy} gates={gates} grantLines={grantLines} onRun={run} />
          <div>
            <Button disabled={busy !== null} onClick={recheck} size="sm" variant="outline">
              {c.toolhostCuRecheck}
            </Button>
          </div>
        </>
      )}
      {gates.waylandWarn && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-warning)">{c.toolhostCuWayland}</div>
      )}
      {report.ready === true && <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuReady}</div>}
      {error && <ErrorBanner>{error}</ErrorBanner>}
    </div>
  )
}

/** What the probe still wants, derived once from the doctor report so the
 *  section and its blocks read the same gates. */
interface ComputerUseGates {
  /** cua-driver's doctor JSON uses ok/fail/skip (permissions._doctor passes it
   *  through verbatim); anything not ok/skip is a problem row the operator should see. */
  failedChecks: ComputerUseCheck[]
  lowDisk: boolean
  needsGrants: boolean
  needsInstall: boolean
  waylandWarn: boolean
}

function computerUseGates(report: ComputerUseReport): ComputerUseGates {
  return {
    failedChecks: report.checks.filter(row => row.status !== 'ok' && row.status !== 'skip'),
    lowDisk: report.free_bytes !== null && report.free_bytes < report.estimated_bytes,
    needsGrants: report.can_grant && report.accessibility !== true,
    needsInstall: !report.installed,
    waylandWarn: report.warnings.includes('wayland_x11_recommended')
  }
}

/** The install gate: what is missing, the download's cost against free space,
 *  and the live pm progress while the ensure runs. */
function ComputerUseInstall({
  busy,
  gates,
  liveEvent,
  onRun,
  report
}: {
  busy: 'grant' | 'install' | null
  gates: ComputerUseGates
  liveEvent: ComputerUseEvent | null
  onRun: (op: 'grant' | 'install') => void
  report: ComputerUseReport
}) {
  const { t } = useI18n()
  const c = t.settings.config
  const progress = busy === 'install' && liveEvent?.kind === 'progress' ? liveEvent : null

  return (
    <>
      <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuDesc}</div>
      {report.missing.length > 0 && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          {c.toolhostCuMissingDriver(report.missing.join(', '))}
        </div>
      )}
      {report.free_bytes !== null && (
        <div className={`text-[length:var(--conversation-caption-font-size)] ${gates.lowDisk ? 'text-(--ui-warning)' : 'text-(--ui-text-tertiary)'}`}>
          {c.toolhostCuDisk(megabytes(report.estimated_bytes), megabytes(report.free_bytes))}
        </div>
      )}
      {progress && (
        <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
          {c.toolhostCuProgress(progress.package, progress.stage, progress.total > 0 ? Math.min(100, Math.round((progress.done / progress.total) * 100)) : 0)}
        </div>
      )}
      <Button disabled={busy !== null} onClick={() => void onRun('install')} size="sm" variant="outline">
        {busy === 'install' ? c.toolhostCuInstalling : c.toolhostCuInstallDriver}
      </Button>
    </>
  )
}

/** The two things that keep a present driver from driving: the TCC grants the
 *  driver raises the system dialog for, and the doctor rows still failing. */
function ComputerUseGrants({
  busy,
  gates,
  grantLines,
  onRun
}: {
  busy: 'grant' | 'install' | null
  gates: ComputerUseGates
  grantLines: string[]
  onRun: (op: 'grant' | 'install') => void
}) {
  const { t } = useI18n()
  const c = t.settings.config

  return (
    <>
      {gates.needsGrants && (
        <div className="grid gap-1.5">
          <div className="text-[length:var(--conversation-caption-font-size)] font-medium text-foreground">{c.toolhostCuGrantTitle}</div>
          <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuGrantDesc}</div>
          {busy === 'grant' && (
            <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">{c.toolhostCuGrantRunning}</div>
          )}
          {grantLines.length > 0 && (
            <LogView className="max-h-32">{grantLines.join('\n')}</LogView>
          )}
          <Button disabled={busy !== null} onClick={() => void onRun('grant')} size="sm" variant="outline">
            {busy === 'grant' ? c.toolhostCuGrantRunning : c.toolhostCuGrantButton}
          </Button>
        </div>
      )}
      {gates.failedChecks.length > 0 && (
        <div className="grid gap-0.5">
          <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-warning)">{c.toolhostCuHealthFailed}</div>
          {gates.failedChecks.map(row => (
            <div className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)" key={row.label}>
              {row.label}: {row.message}
            </div>
          ))}
        </div>
      )}
    </>
  )
}
