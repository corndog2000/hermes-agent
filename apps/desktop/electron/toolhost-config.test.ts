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
  writeToolhostConfig
} from './toolhost-config'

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

  it('serializes only the keys a patch carries', () => {
    expect(toolhostConfigPatchValues({ enabled: true, token: 't', wsUrl: 'wss://x/ws' })).toEqual({
      [TOOLHOST_ENABLED_KEY]: '1',
      [TOOLHOST_TOKEN_KEY]: 't',
      [TOOLHOST_WS_URL_KEY]: 'wss://x/ws'
    })
    expect(toolhostConfigPatchValues({})).toEqual({})
    expect(toolhostConfigPatchValues({ enabled: false })).toEqual({ [TOOLHOST_ENABLED_KEY]: '0' })
  })
})

describe('readToolhostConfig / writeToolhostConfig', () => {
  const freshFile = () => path.join(mkdtempSync(path.join(tmpdir(), 'toolhost-config-')), 'ui-preferences.json')

  it('reads an absent store as disabled with empty config', () => {
    expect(readToolhostConfig(freshFile())).toEqual({ enabled: false, token: '', wsUrl: '' })
  })

  it('round-trips a patch through the shared store document', async () => {
    const file = freshFile()

    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(file, JSON.stringify({ version: 1, generation: 'g', revision: 3, values: { keep: 'me' } }), 'utf8')

    const next = await writeToolhostConfig(file, { enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' })

    expect(next).toEqual({ enabled: true, token: 'sekret', wsUrl: 'wss://g/api/plugins/local-run/ws' })

    const doc = JSON.parse(readFileSync(file, 'utf8')) as { values: Record<string, string> }

    // Merged, not clobbered: the other key survives, and the read side agrees.
    expect(doc.values.keep).toBe('me')
    expect(readToolhostConfig(file)).toEqual(next)
  })

  it('clears a token by writing the empty string (the store has no delete in this path)', async () => {
    const file = freshFile()

    await writeToolhostConfig(file, { token: 'a' })
    const cleared = await writeToolhostConfig(file, { token: '' })

    expect(cleared.token).toBe('')
  })
})
