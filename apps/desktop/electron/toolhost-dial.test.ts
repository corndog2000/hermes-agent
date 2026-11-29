import { describe, expect, it, vi } from 'vitest'

import { resolveToolhostDial, type ToolhostDialConnection, type ToolhostDialDeps } from './toolhost-dial'

const OAUTH_REMOTE: ToolhostDialConnection = {
  authMode: 'oauth',
  baseUrl: 'https://hg.example',
  headers: { 'X-Stored': 'stored' }
}

function deps(connection: ToolhostDialConnection | null): ToolhostDialDeps & { mintWsTicket: ReturnType<typeof vi.fn> } {
  return {
    localRunWsUrl: baseUrl => `${baseUrl.replace(/^http/, 'ws')}/api/plugins/local-run/ws`,
    log: () => undefined,
    matchesBaseUrl: (url, baseUrl) => new URL(url).host === new URL(baseUrl).host,
    mintWsTicket: vi.fn(async () => 'tkt'),
    nativeAccessToken: async () => 'bearer-1',
    primaryConnection: async () => connection,
    remoteHeaders: () => ({ 'CF-Access-Client-Id': 'svc' }),
    sanitizeHeader: value => value,
    sessionCookie: () => 'session=1'
  }
}

describe('resolveToolhostDial', () => {
  it('follows the primary connection with its credentials and a fresh ticket', async () => {
    expect(await resolveToolhostDial('', deps(OAUTH_REMOTE))).toEqual({
      headers: {
        Authorization: 'Bearer bearer-1',
        'CF-Access-Client-Id': 'svc',
        Cookie: 'session=1',
        'X-Stored': 'stored'
      },
      url: 'wss://hg.example/api/plugins/local-run/ws?ticket=tkt'
    })
  })

  it('never hands the primary connection credentials to a persisted URL on another host', async () => {
    const d = deps(OAUTH_REMOTE)

    expect(await resolveToolhostDial('wss://lan-box:9119/api/plugins/local-run/ws', d)).toEqual({
      headers: {},
      url: 'wss://lan-box:9119/api/plugins/local-run/ws'
    })
    expect(d.mintWsTicket).not.toHaveBeenCalled()
  })

  it('has nowhere to dial without a persisted URL or a connection', async () => {
    expect(await resolveToolhostDial('  ', deps(null))).toEqual({ headers: {}, url: '' })
  })
})
