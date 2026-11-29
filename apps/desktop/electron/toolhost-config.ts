/**
 * toolhost-config.ts
 *
 * The ToolHost's settings. The toggle and the dial URL live in the shared
 * machine ui-preferences document (`<HERMES_HOME>/ui-preferences.json`, shared
 * with the Webapp's Python twin). The token never goes there: that document is
 * broadcast to every window and readable and writable over /api/ui-preferences.
 * The token sits in its own userData secret file instead, encoded by the app's
 * desktop-secret codec (encryptDesktopSecret/decryptDesktopSecret under the
 * opt-in secret-storage policy). main's rewriteAllStoredSecrets re-encodes it
 * with every other stored secret through `rewriteToolhostToken`.
 */

import fs from 'node:fs'

import { readUiPreferences, writeUiPreferences } from './ui-preferences'

export const TOOLHOST_ENABLED_KEY = 'hermes.desktop.toolhost.enabled'
export const TOOLHOST_WS_URL_KEY = 'hermes.desktop.toolhost.ws_url'

/** main's desktop-secret codec; a stored secret is opaque here. */
export interface ToolhostSecretCodec {
  encrypt: (plain: string) => unknown
  decrypt: (secret: unknown) => string
}

/** Where the settings live: the machine store plus the token's secret file. */
export interface ToolhostConfigStore {
  preferencesFile: string
  tokenFile: string
  secrets: ToolhostSecretCodec
  /** main's owner-only atomic writer (hardening.ts writeSecretFileAtomic);
   *  injected so the renderer's type graph never pulls in hardening.ts. */
  writeSecretFile: (file: string, contents: string) => void
}

/** Main-process view, token included. Never crosses to the renderer. */
export interface ToolhostConfig {
  enabled: boolean
  token: string
  wsUrl: string
}

/** What `hermes:toolhost:get-config` / `set-config` hand the renderer. */
export interface ToolhostConfigWire {
  enabled: boolean
  tokenSet: boolean
  wsUrl: string
}

/** `hermes:toolhost:set-config` payload: an omitted `token` keeps the stored
 *  one, `''` clears it. */
export interface ToolhostConfigPatch {
  enabled?: boolean
  token?: string
  wsUrl?: string
}

/** Store values → config. Missing keys are off/empty: nothing is dialed out. */
export function parseToolhostConfig(values: Readonly<Record<string, null | string | undefined>>): Omit<ToolhostConfig, 'token'> {
  return {
    enabled: values[TOOLHOST_ENABLED_KEY] === '1',
    wsUrl: values[TOOLHOST_WS_URL_KEY] ?? ''
  }
}

/** Config patch → store values. Only the keys the patch carries are written. */
export function toolhostConfigPatchValues(patch: ToolhostConfigPatch): Record<string, string> {
  const values: Record<string, string> = {}

  if (patch.enabled !== undefined) {
    values[TOOLHOST_ENABLED_KEY] = patch.enabled ? '1' : '0'
  }

  if (patch.wsUrl !== undefined) {
    values[TOOLHOST_WS_URL_KEY] = patch.wsUrl
  }

  return values
}

export function toolhostConfigWire(config: ToolhostConfig): ToolhostConfigWire {
  return { enabled: config.enabled, tokenSet: config.token !== '', wsUrl: config.wsUrl }
}

function readStoredToken(tokenFile: string): unknown {
  let parsed: unknown

  try {
    parsed = JSON.parse(fs.readFileSync(tokenFile, 'utf8'))
  } catch {
    return null // no token saved yet
  }

  return parsed && typeof parsed === 'object' && 'token' in parsed ? parsed.token : null
}

function writeStoredToken(store: Pick<ToolhostConfigStore, 'tokenFile' | 'writeSecretFile'>, secret: unknown): void {
  store.writeSecretFile(store.tokenFile, JSON.stringify({ token: secret ?? null }))
}

export function readToolhostConfig(store: ToolhostConfigStore): ToolhostConfig {
  return {
    ...parseToolhostConfig(readUiPreferences(store.preferencesFile).values),
    token: store.secrets.decrypt(readStoredToken(store.tokenFile))
  }
}

export async function writeToolhostConfig(store: ToolhostConfigStore, patch: ToolhostConfigPatch): Promise<ToolhostConfig> {
  if (patch.token !== undefined) {
    writeStoredToken(store, patch.token ? store.secrets.encrypt(patch.token) : null)
  }

  const values = toolhostConfigPatchValues(patch)

  if (Object.keys(values).length > 0) {
    await writeUiPreferences(store.preferencesFile, { values })
  }

  return readToolhostConfig(store)
}

/** rewriteAllStoredSecrets' hook: re-encode the stored token when it needs it.
 *  Returns whether the file was rewritten. */
export function rewriteToolhostToken(
  store: Pick<ToolhostConfigStore, 'tokenFile' | 'writeSecretFile'>,
  shouldRewrite: (secret: unknown) => boolean,
  reencode: (secret: unknown) => unknown
): boolean {
  const secret = readStoredToken(store.tokenFile)

  if (!shouldRewrite(secret)) {
    return false
  }

  writeStoredToken(store, reencode(secret))

  return true
}
