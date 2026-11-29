/**
 * toolhost-dial.ts
 *
 * Where the ToolHost child dials and which credentials ride along, derived per
 * spawn from the app's primary backend connection. With no persisted dial URL
 * the child dials the local-run endpoint of that connection, so it follows the
 * gateway the user is chatting through.
 *
 * The URL and its credentials come from one function so they cannot disagree:
 * the connection's headers, its native-OAuth bearer, configured proxy headers,
 * the mirrored session cookie and the single-use WS ticket only ever go to that
 * connection's own base URL. A persisted URL naming another host gets the URL
 * alone. The proxy in front of a remote gateway challenges every WS upgrade, so
 * the child needs the same session headers the app's own gateway socket rides
 * (Chromium adds cookies internally; the python child has no jar). A refused
 * handshake exits the child, the supervisor respawns, and the next spawn
 * re-derives and re-mints.
 *
 * Dependency-injected (no electron import): main supplies the connection lookup
 * and its credential sources.
 */

export interface ToolhostDialConnection {
  authMode?: string
  baseUrl?: string
  headers?: Record<string, string>
}

export interface ToolhostDial {
  url: string
  headers: Record<string, string>
}

export interface ToolhostDialDeps {
  /** The primary registry connection when its backend is already up. Passive:
   *  it never spawns a backend or starts an SSH bootstrap; null otherwise. */
  primaryConnection: () => Promise<ToolhostDialConnection | null>
  localRunWsUrl: (baseUrl: string) => string
  matchesBaseUrl: (url: string, baseUrl: string) => boolean
  mintWsTicket: (baseUrl: string, headers: Record<string, string>) => Promise<string>
  nativeAccessToken: (baseUrl: string) => Promise<null | string | undefined>
  remoteHeaders: (baseUrl: string) => Record<string, unknown>
  sessionCookie: (baseUrl: string) => null | string | undefined
  sanitizeHeader: (value: string) => string
  log: (message: string) => void
}

async function connectionHeaders(baseUrl: string, stored: Record<string, string>, deps: ToolhostDialDeps): Promise<Record<string, string>> {
  const headers: Record<string, string> = { ...stored }

  try {
    // The native-flow bearer is the session (refreshed on demand like every
    // other remote REST call); configured per-connection/proxy headers and
    // the mirrored cookie fill in what the stored headers lack.
    const bearer = await deps.nativeAccessToken(baseUrl)

    if (bearer) {
      headers.Authorization = deps.sanitizeHeader(`Bearer ${bearer}`)
    }

    for (const [name, value] of Object.entries(deps.remoteHeaders(baseUrl))) {
      headers[name] ??= deps.sanitizeHeader(String(value))
    }

    const cookie = deps.sessionCookie(baseUrl)

    if (cookie && headers.Cookie === undefined) {
      headers.Cookie = deps.sanitizeHeader(cookie)
    }
  } catch (error) {
    deps.log(`[toolhost] dial header build failed; dialing with stored headers: ${error instanceof Error ? error.message : String(error)}`)
  }

  return headers
}

export async function resolveToolhostDial(persistedUrl: string, deps: ToolhostDialDeps): Promise<ToolhostDial> {
  const connection = await deps.primaryConnection()
  const baseUrl = connection?.baseUrl ?? ''
  const url = persistedUrl.trim() || (baseUrl ? deps.localRunWsUrl(baseUrl) : '')

  if (!url || !baseUrl || !deps.matchesBaseUrl(url, baseUrl)) {
    return { headers: {}, url }
  }

  const headers = await connectionHeaders(baseUrl, connection?.headers ?? {}, deps)

  if (connection?.authMode !== 'oauth') {
    return { headers, url }
  }

  try {
    const ticket = await deps.mintWsTicket(baseUrl, connection.headers ?? {})

    return { headers, url: `${url}${url.includes('?') ? '&' : '?'}ticket=${encodeURIComponent(ticket)}` }
  } catch (error) {
    deps.log(`[toolhost] remote WS ticket mint failed; dialing without it: ${error instanceof Error ? error.message : String(error)}`)

    return { headers, url }
  }
}
