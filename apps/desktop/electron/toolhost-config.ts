/**
 * toolhost-config.ts
 *
 * The ToolHost's settings, in the shared machine ui-preferences document
 * (`<HERMES_HOME>/ui-preferences.json`): the toggle and the device-side
 * confirmation policy. There is no dial URL and no credential here: the child
 * always follows the app's primary connection (toolhost-dial.ts), which
 * supplies both together at spawn.
 */

import { readUiPreferences, writeUiPreferences } from './ui-preferences'

export const TOOLHOST_ENABLED_KEY = 'hermes.desktop.toolhost.enabled'
export const TOOLHOST_CONFIRM_KEY = 'hermes.desktop.toolhost.confirm'

/** Which calls the device asks about before running (LOCALRUN_CONFIRM):
 *  `dangerous` only the always-on gates, `changes` also every call that
 *  changes state or leaves the machine, `all` also reads. */
export type ToolhostConfirmMode = 'all' | 'changes' | 'dangerous'

export const DEFAULT_TOOLHOST_CONFIRM: ToolhostConfirmMode = 'changes'

const CONFIRM_MODES: Record<ToolhostConfirmMode, true> = { all: true, changes: true, dangerous: true }

export const isToolhostConfirmMode = (value: unknown): value is ToolhostConfirmMode =>
  typeof value === 'string' && value in CONFIRM_MODES

/** Where the settings live. */
export interface ToolhostConfigStore {
  preferencesFile: string
}

export interface ToolhostConfig {
  enabled: boolean
  confirm: ToolhostConfirmMode
}

/** What `hermes:toolhost:get-config` / `set-config` hand the renderer. */
export type ToolhostConfigWire = ToolhostConfig

/** `hermes:toolhost:set-config` payload: only the keys it carries change. */
export type ToolhostConfigPatch = Partial<ToolhostConfig>

/** Store values → config. Missing keys are off; an unknown mode is the default. */
export function parseToolhostConfig(values: Readonly<Record<string, null | string | undefined>>): ToolhostConfig {
  const confirm = values[TOOLHOST_CONFIRM_KEY]

  return {
    confirm: isToolhostConfirmMode(confirm) ? confirm : DEFAULT_TOOLHOST_CONFIRM,
    enabled: values[TOOLHOST_ENABLED_KEY] === '1'
  }
}

/** Config patch → store values. Only the keys the patch carries are written. */
export function toolhostConfigPatchValues(patch: ToolhostConfigPatch): Record<string, string> {
  const values: Record<string, string> = {}

  if (patch.enabled !== undefined) {
    values[TOOLHOST_ENABLED_KEY] = patch.enabled ? '1' : '0'
  }

  if (patch.confirm !== undefined) {
    values[TOOLHOST_CONFIRM_KEY] = patch.confirm
  }

  return values
}

export function readToolhostConfig(store: ToolhostConfigStore): ToolhostConfig {
  return parseToolhostConfig(readUiPreferences(store.preferencesFile).values)
}

export async function writeToolhostConfig(store: ToolhostConfigStore, patch: ToolhostConfigPatch): Promise<ToolhostConfig> {
  const values = toolhostConfigPatchValues(patch)

  if (Object.keys(values).length > 0) {
    await writeUiPreferences(store.preferencesFile, { values })
  }

  return readToolhostConfig(store)
}
