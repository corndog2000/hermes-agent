/**
 * toolhost-config.ts
 *
 * The ToolHost's machine-store keys, read/written through the shared
 * ui-preferences document (`<HERMES_HOME>/ui-preferences.json`, shared with the
 * Webapp's Python twin). Parse/serialize are pure so the key contract is
 * unit-testable without touching disk.
 *
 * The token is a credential and the shared document is broadcast to every
 * window and served by GET /api/ui-preferences, so it is stored encrypted at
 * rest (`enc:v1:<base64>` via Electron safeStorage, injected — same posture as
 * the gateway-connections store). Legacy plaintext values still read for
 * migration; the next save rewrites them encrypted.
 */

import { readUiPreferences, writeUiPreferences } from './ui-preferences'

export const TOOLHOST_ENABLED_KEY = 'hermes.desktop.toolhost.enabled'
export const TOOLHOST_TOKEN_KEY = 'hermes.desktop.toolhost.token'
export const TOOLHOST_WS_URL_KEY = 'hermes.desktop.toolhost.ws_url'

const ENCRYPTED_PREFIX = 'enc:v1:'

export interface ToolhostCrypto {
  encrypt: (plain: string) => string
  decrypt: (sealed: string) => string
}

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

function decodeToken(raw: null | string | undefined, crypto?: ToolhostCrypto): string {
  if (!raw) {
    return ''
  }

  if (!raw.startsWith(ENCRYPTED_PREFIX)) {
    return raw
  }

  try {
    return crypto ? crypto.decrypt(raw.slice(ENCRYPTED_PREFIX.length)) : ''
  } catch {
    return ''
  }
}

function encodeToken(plain: string, crypto?: ToolhostCrypto): string {
  if (!plain) {
    return ''
  }

  if (!crypto) {
    throw new Error('Secure token storage is unavailable, so Hermes Desktop cannot save the ToolHost token.')
  }

  return ENCRYPTED_PREFIX + crypto.encrypt(plain)
}

/** Store values → config. Missing keys are off/empty: nothing is dialed out. */
export function parseToolhostConfig(values: Readonly<Record<string, null | string | undefined>>,
                                   crypto?: ToolhostCrypto): ToolhostConfig {
  return {
    enabled: values[TOOLHOST_ENABLED_KEY] === '1',
    token: decodeToken(values[TOOLHOST_TOKEN_KEY], crypto),
    wsUrl: values[TOOLHOST_WS_URL_KEY] ?? ''
  }
}

/** Config patch → store values. Only the keys the patch carries are written;
 *  a token patch is sealed with `crypto` before it reaches the document. */
export function toolhostConfigPatchValues(patch: ToolhostConfigPatch, crypto?: ToolhostCrypto): Record<string, string> {
  const values: Record<string, string> = {}

  if (patch.enabled !== undefined) {
    values[TOOLHOST_ENABLED_KEY] = patch.enabled ? '1' : '0'
  }

  if (patch.token !== undefined) {
    values[TOOLHOST_TOKEN_KEY] = encodeToken(patch.token, crypto)
  }

  if (patch.wsUrl !== undefined) {
    values[TOOLHOST_WS_URL_KEY] = patch.wsUrl
  }

  return values
}

export function readToolhostConfig(file: string, crypto?: ToolhostCrypto): ToolhostConfig {
  return parseToolhostConfig(readUiPreferences(file).values, crypto)
}

export async function writeToolhostConfig(file: string, patch: ToolhostConfigPatch,
                                          crypto?: ToolhostCrypto): Promise<ToolhostConfig> {
  const snapshot = await writeUiPreferences(file, { values: toolhostConfigPatchValues(patch, crypto) })

  return parseToolhostConfig(snapshot.values, crypto)
}
