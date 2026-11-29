import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { describe, expect, it, vi } from 'vitest'

import type { BrowserDepsManager } from './browser-deps'
import type { ComputerUseManager } from './toolhost-computer-use'
import { registerToolhostIpc } from './toolhost-ipc'
import { answerLine, createToolhostPromptBroker } from './toolhost-prompts'
import type { ToolhostStatus, ToolhostSupervisor } from './toolhost-supervisor'

const RENDERER_URL = 'file:///app/dist/index.html'

const windows = vi.hoisted(() => new Map<object, { isDestroyed: () => boolean }>())

vi.mock('electron', () => ({
  BrowserWindow: {
    fromWebContents: (sender: object) => windows.get(sender) ?? null,
    getAllWindows: () => []
  }
}))

type Listener = (event: unknown, ...args: unknown[]) => unknown

interface FakeSender {
  mainFrame: { url: string }
}

/** An invoke event from the main frame of an app window at *url*. */
function appEvent(url = `${RENDERER_URL}#/settings`): { sender: FakeSender; senderFrame: { url: string } } {
  const sender: FakeSender = { mainFrame: { url } }

  windows.set(sender, { isDestroyed: () => false })

  return { sender, senderFrame: sender.mainFrame }
}

const STATUS: ToolhostStatus = {
  attempts: 0,
  deviceId: null,
  enabled: false,
  gateway: null,
  lastError: null,
  nextRetryAt: null,
  pid: null,
  state: 'disabled'
}

function harness() {
  const handlers = new Map<string, Listener>()
  const written: string[] = []
  const prompts = createToolhostPromptBroker({ log: () => undefined, nonce: () => 'n'.repeat(32) })
  const session = prompts.open(line => written.push(line))
  const afterConfigSaved = vi.fn()
  const setEnabled = vi.fn(async () => STATUS)

  const supervisor = {
    getStatus: () => STATUS,
    onStatusChanged: () => () => undefined,
    setEnabled
  } as unknown as ToolhostSupervisor

  registerToolhostIpc({
    afterConfigSaved,
    browserDeps: { onProgressChanged: () => () => undefined } as unknown as BrowserDepsManager,
    computerUse: { onEvent: () => () => undefined } as unknown as ComputerUseManager,
    config: { preferencesFile: path.join(mkdtempSync(path.join(tmpdir(), 'toolhost-ipc-')), 'ui-preferences.json') },
    ipcMain: { handle: (channel, listener) => void handlers.set(channel, listener) },
    prompts,
    readDeviceId: async () => 'dev-1',
    rendererUrl: () => RENDERER_URL,
    supervisor
  })

  const invoke = (channel: string, event: unknown, payload?: unknown) => handlers.get(`hermes:toolhost:${channel}`)!(event, payload)

  return { afterConfigSaved, handlers, invoke, prompts, session, setEnabled, written }
}

describe('registerToolhostIpc', () => {
  it('answers the app renderer main frame', async () => {
    const h = harness()

    expect(await h.invoke('get-device-id', appEvent())).toBe('dev-1')
    expect(await h.invoke('get-config', appEvent())).toEqual({ confirm: 'changes', enabled: false })
  })

  it('refuses every channel to a subframe, a foreign page, or a sender with no app window', async () => {
    const h = harness()
    const subframe = { ...appEvent(), senderFrame: { url: RENDERER_URL } }
    const foreign = appEvent('https://evil.example/index.html')
    const orphan = { sender: { mainFrame: { url: RENDERER_URL } }, senderFrame: { url: RENDERER_URL } }

    orphan.senderFrame = orphan.sender.mainFrame

    for (const channel of h.handlers.keys()) {
      for (const event of [subframe, foreign, orphan]) {
        expect(() => h.handlers.get(channel)!(event, { enabled: true })).toThrow('untrusted sender')
      }
    }

    expect(h.setEnabled).not.toHaveBeenCalled()
  })

  it('restarts the child when the confirm policy changes, and only then', async () => {
    const h = harness()

    expect(await h.invoke('set-config', appEvent(), { confirm: 'all' })).toEqual({ confirm: 'all', enabled: false })
    expect(h.afterConfigSaved).toHaveBeenCalledTimes(1)

    await h.invoke('set-config', appEvent(), { confirm: 'all', wsUrl: 'wss://attacker/ws' })
    await h.invoke('set-config', appEvent(), { confirm: 'everything' })
    expect(h.afterConfigSaved).toHaveBeenCalledTimes(1)
  })

  it('lists open prompts and writes an answer to the child stdin', async () => {
    const h = harness()

    h.session.receive(`LOCALRUN1 ${h.session.nonce} {"t":"prompt","id":"c1","kind":"confirm","data":{"tool":"terminal"}}`)

    expect(await h.invoke('get-prompts', appEvent())).toEqual([{ allowSession: false, id: 'c1', kind: 'confirm', tool: 'terminal' }])

    await h.invoke('answer-prompt', appEvent(), { id: 'c1', value: 'once' })
    expect(h.written).toEqual([answerLine('c1', 'once')])
    expect(h.prompts.list()).toEqual([])
  })
})
