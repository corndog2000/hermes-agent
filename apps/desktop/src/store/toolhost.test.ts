import { afterEach, describe, expect, it, vi } from 'vitest'

interface Prompt {
  id: string
  kind: string
  title?: string
}

interface Status {
  deviceId: null | string
  enabled: boolean
  state: string
}

const status = (patch: Partial<Status> = {}): Status => ({ deviceId: 'dev-a', enabled: true, state: 'running', ...patch })

let pushPrompt: (prompt: Prompt) => void = () => undefined
let pushWithdrawn: (event: { id: string }) => void = () => undefined
let pushStatus: (status: Status) => void = () => undefined

// The store reads the preload bridge and subscribes once at module load, so each
// test imports a fresh copy after installing its own bridge.
async function load(pending: Prompt[] = []) {
  vi.resetModules()

  const answerPrompt = vi.fn(async (_answer: { id: string; value: unknown }) => undefined)

  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
    toolhost: {
      answerPrompt,
      getConfig: () => Promise.withResolvers().promise,
      getPrompts: async () => pending,
      getStatus: () => Promise.withResolvers().promise,
      onBrowserProgress: () => () => undefined,
      onComputerUseEvent: () => () => undefined,
      onPrompt: (callback: typeof pushPrompt) => {
        pushPrompt = callback

        return () => undefined
      },
      onPromptWithdrawn: (callback: typeof pushWithdrawn) => {
        pushWithdrawn = callback

        return () => undefined
      },
      onStatus: (callback: typeof pushStatus) => {
        pushStatus = callback

        return () => undefined
      }
    }
  }

  const store = await import('./toolhost')
  const identity = await import('@/lib/client-identity')
  store.connectToolhost()
  await Promise.resolve()
  await Promise.resolve()

  return { answerPrompt, identity, store }
}

const ids = (prompts: Prompt[]) => prompts.map(prompt => prompt.id)

afterEach(() => {
  delete (window as { hermesDesktop?: unknown }).hermesDesktop
})

describe('ToolHost prompt queue', () => {
  it('queues prompts pending at startup and pushed later, once each, and drops withdrawn ones', async () => {
    const { store } = await load([{ id: 'p1', kind: 'secret' }])

    expect(ids(store.$toolhostPrompts.get())).toEqual(['p1'])

    pushPrompt({ id: 'p2', kind: 'confirm' })
    pushPrompt({ id: 'p2', kind: 'confirm' })
    expect(ids(store.$toolhostPrompts.get())).toEqual(['p1', 'p2'])

    pushWithdrawn({ id: 'p1' })
    pushWithdrawn({ id: 'gone' })
    expect(ids(store.$toolhostPrompts.get())).toEqual(['p2'])
  })

  it('answers over the local bridge and closes the prompt at once', async () => {
    const { answerPrompt, store } = await load()

    for (const [id, value] of [
      ['c1', 'once'],
      ['c2', 'session'],
      ['c3', 'deny']
    ]) {
      pushPrompt({ id, kind: 'confirm' })
      await store.answerToolhostPrompt(id, value)
      expect(answerPrompt).toHaveBeenLastCalledWith({ id, value })
    }

    expect(store.$toolhostPrompts.get()).toEqual([])
  })
})

describe('ToolHost routing hint', () => {
  it("labels the client with this machine's device id only while the ToolHost is enabled", async () => {
    const { identity } = await load()
    const label = async () => (await identity.desktopClientIdentity()).device_id

    expect(await label()).toBeUndefined()

    pushStatus(status())
    expect(await label()).toBe('dev-a')

    pushStatus(status({ deviceId: null }))
    expect(await label()).toBeUndefined()

    pushStatus(status({ deviceId: 'dev-b', enabled: false, state: 'disabled' }))
    expect(await label()).toBeUndefined()
  })
})
