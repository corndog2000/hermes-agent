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
    mintWsTicket: vi.fn(async () => 'tkt'),
    nativeAccessToken: async () => 'bearer-1',
    primaryConnection: async () => connection,
    remoteHeaders: () => ({ 'CF-Access-Client-Id': 'svc' }),
    sanitizeHeader: value => value,
    sessionCookie: () => 'session=1'
  }
}

describe('resolveToolhostDial', () => {
  it('follows the primary connection with its credentials and a fresh ticket kept out of the URL', async () => {
    expect(await resolveToolhostDial(deps(OAUTH_REMOTE))).toEqual({
      gateway: 'hg.example',
      headers: {
        Authorization: 'Bearer bearer-1',
        'CF-Access-Client-Id': 'svc',
        Cookie: 'session=1',
        'X-Stored': 'stored'
      },
      ticket: 'tkt',
      url: 'wss://hg.example/api/plugins/local-run/ws'
    })
  })

  it('refuses a remote gateway over plain http before building any credential', async () => {
    const d = deps({ authMode: 'oauth', baseUrl: 'http://hg.example:8642' })

    await expect(resolveToolhostDial(d)).rejects.toThrow('refusing to dial hg.example:8642 over http')
    expect(d.mintWsTicket).not.toHaveBeenCalled()
  })

  it('allows plain http to a loopback gateway, without a ticket outside oauth', async () => {
    for (const baseUrl of ['http://127.0.0.1:9119', 'http://localhost:9119', 'http://[::1]:9119']) {
      const dial = await resolveToolhostDial(deps({ authMode: 'token', baseUrl }))

      expect(dial?.url).toBe(`${baseUrl.replace(/^http/, 'ws')}/api/plugins/local-run/ws`)
      expect(dial?.ticket).toBe('')
    }
  })

  it('has nowhere to dial without a primary connection', async () => {
    expect(await resolveToolhostDial(deps(null))).toBeNull()
  })
})
