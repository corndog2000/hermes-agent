/**
 * toolhost-config.ts
 *
 * The ToolHost's machine-store keys, read/written through the shared
 * ui-preferences document (`<HERMES_HOME>/ui-preferences.json`, shared with the
 * Webapp's Python twin). Parse/serialize are pure so the key contract is
 * unit-testable without touching disk.
 */

import { readUiPreferences, writeUiPreferences } from './ui-preferences'

export const TOOLHOST_ENABLED_KEY = 'hermes.desktop.toolhost.enabled'
export const TOOLHOST_TOKEN_KEY = 'hermes.desktop.toolhost.token'
export const TOOLHOST_WS_URL_KEY = 'hermes.desktop.toolhost.ws_url'

export interface ToolhostConfig {
  enabled: boolean
  token: string
  wsUrl: string
}

export interface ToolhostConfigPatch {
  enabled?: boolean
  token?: string
  wsUrl?: string
}

/** Store values → config. Missing keys are off/empty: nothing is dialed out. */
export function parseToolhostConfig(values: Readonly<Record<string, null | string | undefined>>): ToolhostConfig {
  return {
    enabled: values[TOOLHOST_ENABLED_KEY] === '1',
    token: values[TOOLHOST_TOKEN_KEY] ?? '',
    wsUrl: values[TOOLHOST_WS_URL_KEY] ?? ''
  }
}

/** Config patch → store values. Only the keys the patch carries are written. */
export function toolhostConfigPatchValues(patch: ToolhostConfigPatch): Record<string, string> {
  const values: Record<string, string> = {}

  if (patch.enabled !== undefined) {
    values[TOOLHOST_ENABLED_KEY] = patch.enabled ? '1' : '0'
  }

  if (patch.token !== undefined) {
    values[TOOLHOST_TOKEN_KEY] = patch.token
  }

  if (patch.wsUrl !== undefined) {
    values[TOOLHOST_WS_URL_KEY] = patch.wsUrl
  }

  return values
}

export function readToolhostConfig(file: string): ToolhostConfig {
  return parseToolhostConfig(readUiPreferences(file).values)
}

export async function writeToolhostConfig(file: string, patch: ToolhostConfigPatch): Promise<ToolhostConfig> {
  const snapshot = await writeUiPreferences(file, { values: toolhostConfigPatchValues(patch) })

  return parseToolhostConfig(snapshot.values)
}
