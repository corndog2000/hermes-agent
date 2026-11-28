import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  parseToolhostConfig,
  readToolhostConfig,
  TOOLHOST_ENABLED_KEY,
  TOOLHOST_TOKEN_KEY,
  TOOLHOST_WS_URL_KEY,
  toolhostConfigPatchValues,
  type ToolhostCrypto,
  writeToolhostConfig
} from './toolhost-config'

const testCrypto: ToolhostCrypto = {
  encrypt: (plain) => Buffer.from(`sealed:${plain}`, 'utf8').toString('base64'),
  decrypt: (sealed) => {
    const opened = Buffer.from(sealed, 'base64').toString('utf8')

    if (!opened.startsWith('sealed:')) {
      throw new Error('bad seal')
    }

    return opened.slice('sealed:'.length)
  }
}

describe('parseToolhostConfig', () => {
  it('reads only the toolhost keys and treats missing values as off/empty', () => {
    expect(parseToolhostConfig({ [TOOLHOST_ENABLED_KEY]: '1', 'hermes.desktop.theme': 'dark' })).toEqual({
      enabled: true,
      token: '',
      wsUrl: ''
    })
  })

  it('treats any stored value other than "1" as disabled', () => {
    expect(parseToolhostConfig({ [TOOLHOST_ENABLED_KEY]: '0' }).enabled).toBe(false)
  })

  it('unseals enc:v1 tokens and still reads legacy plaintext values', () => {
    const sealed = `enc:v1:${testCrypto.encrypt('sekret')}`

    expect(parseToolhostConfig({ [TOOLHOST_TOKEN_KEY]: sealed }, testCrypto).token).toBe('sekret')
    expect(parseToolhostConfig({ [TOOLHOST_TOKEN_KEY]: 'legacy-plain' }, testCrypto).token).toBe('legacy-plain')
    // Sealed without the keyring: unreadable, treated as unset rather than leaked.
    expect(parseToolhostConfig({ [TOOLHOST_TOKEN_KEY]: sealed }).token).toBe('')
  })

  it('serializes only the keys a patch carries; the token is sealed at rest', () => {
    const values = toolhostConfigPatchValues({ enabled: true, token: 't', wsUrl: 'wss://x/ws' }, testCrypto)

    expect(values).toEqual({
      [TOOLHOST_ENABLED_KEY]: '1',
      [TOOLHOST_TOKEN_KEY]: `enc:v1:${testCrypto.encrypt('t')}`,
      [TOOLHOST_WS_URL_KEY]: 'wss://x/ws'
    })
    expect(toolhostConfigPatchValues({}, testCrypto)).toEqual({})
    expect(toolhostConfigPatchValues({ enabled: false }, testCrypto)).toEqual({ [TOOLHOST_ENABLED_KEY]: '0' })
    expect(toolhostConfigPatchValues({ token: '' }, testCrypto)[TOOLHOST_TOKEN_KEY]).toBe('')
    // No keyring + a non-empty token: refuse to store the credential in the clear.
    expect(() => toolhostConfigPatchValues({ token: 't' })).toThrow(/Secure token storage is unavailable/)
  })
})

describe('readToolhostConfig / writeToolhostConfig', () => {
  const freshFile = () => path.join(mkdtempSync(path.join(tmpdir(), 'toolhost-config-')), 'ui-preferences.json')

  it('reads an absent store as disabled with empty config', () => {
    expect(readToolhostConfig(freshFile())).toEqual({ enabled: false, token: '', wsUrl: '' })
  })

  it('round-trips a patch through the shared store document, encrypted at rest', async () => {
    const file = freshFile()

    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(file, JSON.stringify({ version: 1, generation: 'g', revision: 3, values: { keep: 'me' } }), 'utf8')

    const next = await writeToolhostConfig(file, { enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' }, testCrypto)

    expect(next).toEqual({ enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' })

    const doc = JSON.parse(readFileSync(file, 'utf8')) as { values: Record<string, string> }

    // Merged, not clobbered: the other key survives, the token is never plaintext,
    // and the read side agrees.
    expect(doc.values.keep).toBe('me')
    expect(doc.values[TOOLHOST_TOKEN_KEY]).toMatch(/^enc:v1:/)
    expect(doc.values[TOOLHOST_TOKEN_KEY]).not.toContain('sekret')
    expect(readToolhostConfig(file, testCrypto)).toEqual(next)
  })

  it('clears a token by writing the empty string (the store has no delete in this path)', async () => {
    const file = freshFile()

    await writeToolhostConfig(file, { token: 'a' }, testCrypto)
    const cleared = await writeToolhostConfig(file, { token: '' }, testCrypto)

    expect(cleared.token).toBe('')
  })
})
