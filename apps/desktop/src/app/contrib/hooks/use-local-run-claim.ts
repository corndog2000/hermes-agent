import { useEffect } from 'react'

import { pluginRest } from '@/api/plugins'

interface LocalRunDeviceRow {
  device_id: string
  online: boolean
}

/**
 * Bind the focused chat session to THIS machine's local-run device.
 *
 * The local-run plugin routes tool calls per session key (explicit claim →
 * last-used → configured default → gateway). Without a claim every new
 * session silently executes on the gateway container even while the laptop's
 * ToolHost is online — the plan's "the machine I'm typing on is the agent's
 * hands" only holds once the session claims the machine. This is the pane-side
 * claim the plugin's api.py contract describes ("the Desktop pane claims on
 * last-focus"); the device id comes from the app's own ToolHost supervisor,
 * never from the roster, so a shared gateway can never route a session to
 * someone else's device.
 *
 * An explicit claim already on the session (another device, or one the pane
 * cleared) is left alone; the plugin's own fallback policy still applies.
 * A gateway without the local-run plugin 404s and stays silent.
 */
export function useLocalRunSessionClaim({ enabled, sessionKey }: { enabled: boolean; sessionKey: string | null }): void {
  useEffect(() => {
    if (!enabled || !sessionKey) {
      return
    }

    let cancelled = false

    const claim = async (): Promise<void> => {
      const deviceId = await window.hermesDesktop?.toolhost?.getDeviceId?.()

      if (!deviceId || cancelled) {
        return // no ToolHost has ever run on this machine
      }

      const current = await pluginRest<{ claimed?: string | null }>('local-run', `/devices/claim?session_key=${encodeURIComponent(sessionKey)}`)

      if (cancelled || current?.claimed) {
        return // explicit claim wins
      }

      const roster = await pluginRest<{ devices?: LocalRunDeviceRow[] }>('local-run', '/devices')

      if (cancelled || !(roster?.devices ?? []).some(device => device.device_id === deviceId)) {
        return // this machine is not known to the gateway (yet)
      }

      await pluginRest('local-run', '/devices/claim', { body: { device_id: deviceId, session_key: sessionKey }, method: 'POST' })
    }

    // 404 (plugin not installed), offline gateway, or a claim race: the
    // plugin's routing falls back per its own config — never user-facing.
    claim().catch(() => {})

    return () => {
      cancelled = true
    }
  }, [enabled, sessionKey])
}
