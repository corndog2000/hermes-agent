import { useStore } from '@nanostores/react'
import { useEffect } from 'react'

import { pluginRest } from '@/api/plugins'
import { $toolhostStatus } from '@/store/toolhost'

interface LocalRunDeviceRow {
  device_id: string
  online: boolean
}

// Waits between attempts while this machine's device is not online in the
// gateway's roster yet: a ToolHost that just turned running is still dialing and
// saying hello. About 30 s in total; after that the session routes by the
// plugin's own fallback until the next focus or session switch.
const ROSTER_RETRY_MS = [1000, 2000, 4000, 8000, 15_000]

/** One claim attempt. Resolves true when settled (claimed, already ours, or
 *  superseded) and false while this device is not online at the gateway yet. */
async function claimForThisDevice(sessionKey: string, cancelled: () => boolean): Promise<boolean> {
  const deviceId = await window.hermesDesktop?.toolhost?.getDeviceId?.()

  if (cancelled()) {
    return true
  }

  // A first start writes the id moments after the child is running.
  if (!deviceId) {
    return false
  }

  const [current, roster] = await Promise.all([
    pluginRest<{ claimed?: null | string }>('local-run', `/devices/claim?session_key=${encodeURIComponent(sessionKey)}`),
    pluginRest<{ devices?: LocalRunDeviceRow[] }>('local-run', '/devices')
  ])

  if (cancelled() || current.claimed === deviceId) {
    return true
  }

  // Claiming to a device the gateway can't reach would hard-fail every tool
  // call in the session instead of letting the plugin fall back.
  if (!(roster.devices ?? []).some(device => device.device_id === deviceId && device.online)) {
    return false
  }

  await pluginRest('local-run', '/devices/claim', { body: { device_id: deviceId, session_key: sessionKey }, method: 'POST' })

  return true
}

/**
 * Bind the focused chat session to THIS machine's local-run device (plan §4:
 * the last-focused Desktop window claims its session for its machine).
 *
 * The local-run plugin routes tool calls per session key (explicit claim →
 * last-used → configured default → gateway), and a claim to an offline device
 * fails loud rather than falling back. So the claim moves with focus: whenever
 * this window shows a session whose claim is not this device, it re-claims it —
 * but only while this machine's ToolHost is running and the gateway lists the
 * device online. The device id comes from the app's own ToolHost supervisor,
 * never from the roster, so a shared gateway can never route a session to
 * someone else's device. A gateway without the local-run plugin 404s and stays
 * silent.
 */
export function useLocalRunSessionClaim({ enabled, sessionKey }: { enabled: boolean; sessionKey: string | null }): void {
  const running = useStore($toolhostStatus)?.state === 'running'

  useEffect(() => {
    if (!enabled || !sessionKey || !running) {
      return
    }

    let cancelled = false
    let attempt = 0
    let timer: ReturnType<typeof setTimeout> | undefined

    const run = () => {
      claimForThisDevice(sessionKey, () => cancelled).then(
        settled => {
          if (!settled && !cancelled && attempt < ROSTER_RETRY_MS.length) {
            timer = setTimeout(run, ROSTER_RETRY_MS[attempt])
            attempt += 1
          }
        },
        // 404 (plugin not installed), offline gateway, or a claim race: the
        // plugin's routing applies per its own config — never user-facing.
        () => undefined
      )
    }

    const onFocus = () => {
      clearTimeout(timer)
      attempt = 0
      run()
    }

    run()
    window.addEventListener('focus', onFocus)

    return () => {
      cancelled = true
      clearTimeout(timer)
      window.removeEventListener('focus', onFocus)
    }
  }, [enabled, running, sessionKey])
}
