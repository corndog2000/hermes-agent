import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  parseToolhostConfig,
  readToolhostConfig,
  TOOLHOST_CONFIRM_KEY,
  TOOLHOST_ENABLED_KEY,
  toolhostConfigPatchValues,
  type ToolhostConfigStore,
  writeToolhostConfig
} from './toolhost-config'

function freshStore(): ToolhostConfigStore {
  const dir = mkdtempSync(path.join(tmpdir(), 'toolhost-config-'))

  return { preferencesFile: path.join(dir, 'ui-preferences.json') }
}

describe('parseToolhostConfig', () => {
  it('reads only the toolhost keys; missing or unknown values are off / changes', () => {
    expect(parseToolhostConfig({ [TOOLHOST_ENABLED_KEY]: '1', 'hermes.desktop.theme': 'dark' })).toEqual({
      confirm: 'changes',
      enabled: true
    })
    expect(parseToolhostConfig({ [TOOLHOST_CONFIRM_KEY]: 'nothing', [TOOLHOST_ENABLED_KEY]: '0' })).toEqual({
      confirm: 'changes',
      enabled: false
    })
    expect(parseToolhostConfig({ [TOOLHOST_CONFIRM_KEY]: 'all' }).confirm).toBe('all')
  })

  it('serializes only the keys a patch carries', () => {
    expect(toolhostConfigPatchValues({ confirm: 'dangerous', enabled: true })).toEqual({
      [TOOLHOST_CONFIRM_KEY]: 'dangerous',
      [TOOLHOST_ENABLED_KEY]: '1'
    })
    expect(toolhostConfigPatchValues({})).toEqual({})
  })
})

describe('readToolhostConfig / writeToolhostConfig', () => {
  it('reads an absent store as disabled with the default policy', () => {
    expect(readToolhostConfig(freshStore())).toEqual({ confirm: 'changes', enabled: false })
  })

  it('merges into the shared ui-preferences document and keeps unrelated keys', async () => {
    const store = freshStore()

    mkdirSync(path.dirname(store.preferencesFile), { recursive: true })
    writeFileSync(store.preferencesFile, JSON.stringify({ version: 1, generation: 'g', revision: 3, values: { keep: 'me' } }), 'utf8')

    expect(await writeToolhostConfig(store, { enabled: true })).toEqual({ confirm: 'changes', enabled: true })
    expect(await writeToolhostConfig(store, { confirm: 'all' })).toEqual({ confirm: 'all', enabled: true })
    expect(JSON.parse(readFileSync(store.preferencesFile, 'utf8')).values.keep).toBe('me')
    expect(readToolhostConfig(store)).toEqual({ confirm: 'all', enabled: true })
  })
})
