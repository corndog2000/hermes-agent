/**
 * toolhost-dial.ts
 *
 * Where the ToolHost child dials and which credentials ride along, derived per
 * spawn from the app's primary backend connection: the child always dials the
 * local-run endpoint of the gateway the user is chatting through, and nothing
 * else. There is no separately configured URL.
 *
 * The URL and its credentials come from one connection so they cannot disagree:
 * the connection's headers, its native-OAuth bearer, configured proxy headers,
 * the mirrored session cookie and the single-use WS ticket. The proxy in front
 * of a remote gateway challenges every WS upgrade, so the child needs the same
 * session headers the app's own gateway socket rides (Chromium adds cookies
 * internally; the python child has no jar). The ticket rides apart from the
 * URL (the child offers it as the `hermes-gateway-ticket.` WS subprotocol), so
 * no proxy access log records it. A remote gateway must be https: these
 * credentials never cross a cleartext hop; plain http is for loopback only.
 * A refused handshake exits the child, the supervisor respawns, and the next
 * spawn re-derives and re-mints.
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
  /** Single-use WS ticket; '' when the connection authenticates by headers. */
  ticket: string
  /** The followed gateway's host, for the status surface. */
  gateway: string
}

export interface ToolhostDialDeps {
  /** The primary registry connection when its backend is already up. Passive:
   *  it never spawns a backend or starts an SSH bootstrap; null otherwise. */
  primaryConnection: () => Promise<ToolhostDialConnection | null>
  localRunWsUrl: (baseUrl: string) => string
  mintWsTicket: (baseUrl: string, headers: Record<string, string>) => Promise<string>
  nativeAccessToken: (baseUrl: string) => Promise<null | string | undefined>
  remoteHeaders: (baseUrl: string) => Record<string, unknown>
  sessionCookie: (baseUrl: string) => null | string | undefined
  sanitizeHeader: (value: string) => string
  log: (message: string) => void
}

const LOOPBACK_HOSTNAMES: Record<string, true> = { '[::1]': true, localhost: true }

function isLoopbackHostname(hostname: string): boolean {
  return hostname in LOOPBACK_HOSTNAMES || /^127(?:\.\d{1,3}){3}$/.test(hostname)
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

/** The dial for the next spawn; null when there is no primary connection to
 *  follow. Throws when that connection is a remote gateway over plain http. */
export async function resolveToolhostDial(deps: ToolhostDialDeps): Promise<ToolhostDial | null> {
  const connection = await deps.primaryConnection()
  const baseUrl = connection?.baseUrl ?? ''

  if (!connection || !baseUrl) {
    return null
  }

  const parsed = new URL(baseUrl)

  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLoopbackHostname(parsed.hostname))) {
    throw new Error(`refusing to dial ${parsed.host} over ${parsed.protocol.replace(/:$/, '')}: a remote gateway needs https`)
  }

  const headers = await connectionHeaders(baseUrl, connection.headers ?? {}, deps)
  const dial: ToolhostDial = { gateway: parsed.host, headers, ticket: '', url: deps.localRunWsUrl(baseUrl) }

  if (connection.authMode !== 'oauth') {
    return dial
  }

  try {
    return { ...dial, ticket: await deps.mintWsTicket(baseUrl, connection.headers ?? {}) }
  } catch (error) {
    deps.log(`[toolhost] remote WS ticket mint failed; dialing without it: ${error instanceof Error ? error.message : String(error)}`)

    return dial
  }
}
