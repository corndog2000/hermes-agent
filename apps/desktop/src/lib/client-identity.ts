import type { CanonicalClientIdentity } from '@hermes/shared'

import { isBrowserHostedDesktop } from '@/lib/platform'

// The backend's rule for a label's version: 1-64 printable ASCII, no whitespace.
const VERSION = /^[!-~]{1,64}$/

// What the version readers answer when they know nothing.
const NO_VERSION = new Set(['0.0.0', 'unknown', 'v0.0.0'])

// How long the hello waits for the version. Reading it asks the backend and this machine's install, which
// takes many seconds on a cold start, and until the hello lands this connection's turns carry no client.
const VERSION_WAIT_MS = 1000

let reading: Promise<string> | null = null

// This machine's ToolHost device id while the ToolHost is enabled: the per-turn routing hint that lets a
// gateway send this window's tool calls to this machine (honoured only for the account that registered it).
let routingDeviceId: null | string = null
const identityListeners = new Set<() => void>()

/** Set (or withdraw, with null) the label's `device_id`; a change notifies `onClientIdentityChange` listeners. */
export function setClientDeviceId(deviceId: null | string): void {
  if (deviceId === routingDeviceId) {
    return
  }

  routingDeviceId = deviceId

  for (const listener of identityListeners) {
    listener()
  }
}

/** Called after each label change, so a live connection can re-send its hello. */
export function onClientIdentityChange(listener: () => void): () => void {
  identityListeners.add(listener)

  return () => identityListeners.delete(listener)
}

function usable(candidate: unknown): candidate is string {
  return typeof candidate === 'string' && VERSION.test(candidate) && !NO_VERSION.has(candidate)
}

function readVersion(): Promise<string> {
  // Read once per window. This machine's own build comes first: `appVersion` is a display string that can
  // hold spaces a label may not, and on a source install it names the backend. Behind the browser bridge it
  // is the only one, and it is the serving checkout's version.
  reading ??= Promise.resolve(window.hermesDesktop?.getVersion?.())
    .then(info => [info?.clientVersion, info?.baseVersion, info?.appVersion].find(usable) ?? '')
    .catch(() => '')

  return reading
}

/** The version when it is known within `ms`, else none: the label matters more than its version. */
function versionWithin(ms: number): Promise<string> {
  return new Promise(resolve => {
    const timer = setTimeout(() => resolve(''), ms)

    void readVersion().then(version => {
      clearTimeout(timer)
      resolve(version)
    })
  })
}

/**
 * Which client this window is, for the per-connection hello (`client.capabilities {client}`): the Electron
 * app or the same renderer behind the browser bridge. A label for attribution, plus the ToolHost's
 * `device_id` routing hint while one is set; it grants nothing by itself.
 */
export async function desktopClientIdentity(): Promise<CanonicalClientIdentity> {
  const base: CanonicalClientIdentity = isBrowserHostedDesktop()
    ? { kind: 'webapp', name: 'hermes-webapp' }
    : { kind: 'desktop', name: 'hermes-desktop' }

  const version = await versionWithin(VERSION_WAIT_MS)
  const client = version ? { ...base, version } : base

  // Read after the version wait: the latest hint, not the one current when the hello began.
  return routingDeviceId ? { ...client, device_id: routingDeviceId } : client
}
