import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  parseToolhostConfig,
  readToolhostConfig,
  rewriteToolhostToken,
  TOOLHOST_ENABLED_KEY,
  TOOLHOST_WS_URL_KEY,
  toolhostConfigPatchValues,
  type ToolhostConfigStore,
  toolhostConfigWire,
  writeToolhostConfig
} from './toolhost-config'

/** The shape main's opted-out desktop-secret codec produces ({ encoding: 'plain' }). */
const secrets = {
  decrypt: (secret: unknown) =>
    secret && typeof secret === 'object' && 'value' in secret ? String(secret.value) : '',
  encrypt: (plain: string) => (plain ? { encoding: 'plain', value: plain } : null)
}

function freshStore(): ToolhostConfigStore {
  const dir = mkdtempSync(path.join(tmpdir(), 'toolhost-config-'))

  return {
    preferencesFile: path.join(dir, 'ui-preferences.json'),
    secrets,
    tokenFile: path.join(dir, 'toolhost-token.json'),
    writeSecretFile: (file, contents) => writeFileSync(file, contents)
  }
}

describe('parseToolhostConfig', () => {
  it('reads only the toolhost keys and treats missing values as off/empty', () => {
    expect(parseToolhostConfig({ [TOOLHOST_ENABLED_KEY]: '1', 'hermes.desktop.theme': 'dark' })).toEqual({
      enabled: true,
      wsUrl: ''
    })
    expect(parseToolhostConfig({ [TOOLHOST_ENABLED_KEY]: '0' }).enabled).toBe(false)
  })

  it('serializes only the keys a patch carries and never the token', () => {
    expect(toolhostConfigPatchValues({ enabled: true, token: 't', wsUrl: 'wss://x/ws' })).toEqual({
      [TOOLHOST_ENABLED_KEY]: '1',
      [TOOLHOST_WS_URL_KEY]: 'wss://x/ws'
    })
    expect(toolhostConfigPatchValues({})).toEqual({})
  })
})

describe('readToolhostConfig / writeToolhostConfig', () => {
  it('reads an absent store as disabled with empty config', () => {
    expect(readToolhostConfig(freshStore())).toEqual({ enabled: false, token: '', wsUrl: '' })
  })

  it('keeps the token out of the shared ui-preferences document', async () => {
    const store = freshStore()

    mkdirSync(path.dirname(store.preferencesFile), { recursive: true })
    writeFileSync(store.preferencesFile, JSON.stringify({ version: 1, generation: 'g', revision: 3, values: { keep: 'me' } }), 'utf8')

    const next = await writeToolhostConfig(store, { enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' })

    expect(next).toEqual({ enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' })
    expect(readFileSync(store.preferencesFile, 'utf8')).not.toContain('sekret')
    expect(JSON.parse(readFileSync(store.preferencesFile, 'utf8')).values.keep).toBe('me')
    expect(readToolhostConfig(store)).toEqual(next)
    expect(toolhostConfigWire(next)).toEqual({ enabled: true, tokenSet: true, wsUrl: 'wss://g/api/plugins/local-run/ws' })
  })

  it('keeps the token when a patch omits it and clears it on the empty string', async () => {
    const store = freshStore()

    await writeToolhostConfig(store, { token: 'a' })
    expect((await writeToolhostConfig(store, { wsUrl: 'wss://g/ws' })).token).toBe('a')
    expect((await writeToolhostConfig(store, { token: '' })).token).toBe('')
  })

  it('re-encodes the stored token through the secret-storage rewrite', async () => {
    const store = freshStore()

    await writeToolhostConfig(store, { token: 'a' })

    const needsRewrite = (secret: unknown) => Boolean(secret && typeof secret === 'object' && 'encoding' in secret && secret.encoding === 'plain')

    expect(rewriteToolhostToken(store, needsRewrite, () => ({ encoding: 'sealed', value: 'a' }))).toBe(true)
    expect(rewriteToolhostToken(store, needsRewrite, () => null)).toBe(false)
    expect(JSON.parse(readFileSync(store.tokenFile, 'utf8')).token).toEqual({ encoding: 'sealed', value: 'a' })
  })
})
