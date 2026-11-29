import { afterEach, describe, expect, it, vi } from 'vitest'

interface ApiRequest {
  body?: unknown
  connectionId?: string
  method?: string
  path: string
  profile?: string
}

type Deferred<T> = PromiseWithResolvers<T>

const RUNNING = { attempts: 0, enabled: true, lastError: null, nextRetryAt: null, pid: 7, state: 'running' as const }
const STOPPED = { ...RUNNING, pid: null, state: 'stopped' as const }

const row = (promptId: string, deviceId = 'dev-a') => ({ age_secs: 0, device_id: deviceId, kind: 'secret', prompt_id: promptId })

let hidden = false
Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })

let deviceId: null | string = 'dev-a'
let polls: Deferred<{ prompts: unknown[] }>[] = []
let answers: ApiRequest[] = []
let answerResult: () => Promise<unknown> = async () => ({ ok: true })
let pollRequests: ApiRequest[] = []
let stopLoaded: () => void = () => undefined

const api = vi.fn((request: ApiRequest) => {
  if (request.path === '/api/plugins/local-run/prompts/answer') {
    answers.push(request)

    return answerResult()
  }

  pollRequests.push(request)
  const poll = Promise.withResolvers<{ prompts: unknown[] }>()
  polls.push(poll)

  return poll.promise
})

// The store reads the preload bridge and subscribes once at module load, so each
// test imports a fresh copy after installing its own bridge.
async function load() {
  vi.resetModules()
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
    api,
    toolhost: {
      getConfig: () => Promise.withResolvers().promise,
      getDeviceId: async () => deviceId,
      getStatus: () => Promise.withResolvers().promise,
      onBrowserProgress: () => () => undefined,
      onComputerUseEvent: () => () => undefined,
      onStatus: () => () => undefined
    }
  }

  const store = await import('./toolhost')
  const client = await import('@/api/client')
  store.connectToolhost()
  stopLoaded = () => store.$toolhostStatus.set(null)

  return { client, store }
}

// One macrotask: lets a poll's chained awaits (device id, REST, apply) settle.
const flush = () => new Promise(resolve => setTimeout(resolve, 0))

function showWindow() {
  hidden = false
  document.dispatchEvent(new Event('visibilitychange'))
}

afterEach(() => {
  // A stopped store ignores the visibility events later tests dispatch.
  stopLoaded()
  hidden = false
  deviceId = 'dev-a'
  polls = []
  answers = []
  pollRequests = []
  answerResult = async () => ({ ok: true })
  api.mockClear()
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

describe('ToolHost prompt queue', () => {
  it('polls only while the ToolHost runs, and a poll that lands after stop does not repopulate the queue', async () => {
    const { store } = await load()

    store.$toolhostStatus.set({ ...RUNNING, state: 'starting' })
    await flush()
    expect(polls).toHaveLength(0)

    store.$toolhostStatus.set(RUNNING)
    await vi.waitFor(() => expect(polls).toHaveLength(1))

    store.$toolhostStatus.set(STOPPED)
    polls[0].resolve({ prompts: [row('p1')] })
    await flush()

    expect(store.$toolhostPrompts.get()).toEqual([])
  })

  it('does not resurrect an answered prompt from a poll that was in flight during the answer', async () => {
    const { store } = await load()

    store.$toolhostStatus.set(RUNNING)
    await vi.waitFor(() => expect(polls).toHaveLength(1))
    polls[0].resolve({ prompts: [row('p1')] })
    await vi.waitFor(() => expect(store.$toolhostPrompts.get().map(p => p.prompt_id)).toEqual(['p1']))

    showWindow()
    await vi.waitFor(() => expect(polls).toHaveLength(2))
    await store.answerToolhostPrompt('p1', 'hunter2')
    polls[1].resolve({ prompts: [row('p1')] })
    await flush()
    expect(store.$toolhostPrompts.get()).toEqual([])

    // The gateway still lists it on the next poll (POST not processed yet): still hidden.
    showWindow()
    await vi.waitFor(() => expect(polls).toHaveLength(3))
    polls[2].resolve({ prompts: [row('p1'), row('p2')] })
    await vi.waitFor(() => expect(store.$toolhostPrompts.get().map(p => p.prompt_id)).toEqual(['p2']))
  })

  it('answers through the scope the prompt came from, and wipes the queue when the scope changes', async () => {
    const { client, store } = await load()

    client.setApiRequestConnection('conn-a')
    store.$toolhostStatus.set(RUNNING)
    await vi.waitFor(() => expect(polls).toHaveLength(1))
    expect(pollRequests[0].connectionId).toBe('conn-a')
    polls[0].resolve({ prompts: [row('p1'), row('p2')] })
    await vi.waitFor(() => expect(store.$toolhostPrompts.get()).toHaveLength(2))

    await store.answerToolhostPrompt('p1', 'code')
    expect(answers).toEqual([
      expect.objectContaining({ body: { prompt_id: 'p1', value: 'code' }, connectionId: 'conn-a', method: 'POST' })
    ])

    client.setApiRequestConnection('conn-b')
    expect(store.$toolhostPrompts.get()).toEqual([])

    // A late answer for the old gateway's prompt goes nowhere.
    await store.answerToolhostPrompt('p2', 'secret')
    expect(answers).toHaveLength(1)
  })

  it("shows only this device's prompts, and none while the device id is unknown", async () => {
    deviceId = null
    const { store } = await load()

    store.$toolhostStatus.set(RUNNING)
    await vi.waitFor(() => expect(polls).toHaveLength(1))
    polls[0].resolve({ prompts: [row('p1', 'dev-a'), row('p2', 'dev-b')] })
    await flush()
    expect(store.$toolhostPrompts.get()).toEqual([])

    deviceId = 'dev-a'
    showWindow()
    await vi.waitFor(() => expect(polls).toHaveLength(2))
    polls[1].resolve({ prompts: [row('p1', 'dev-a'), row('p2', 'dev-b')] })
    await vi.waitFor(() => expect(store.$toolhostPrompts.get().map(p => p.prompt_id)).toEqual(['p1']))
  })

  it('stops polling a scope whose gateway lacks the plugin, and pauses while the window is hidden', async () => {
    const { store } = await load()

    hidden = true
    store.$toolhostStatus.set(RUNNING)
    await flush()
    expect(polls).toHaveLength(0)

    showWindow()
    await vi.waitFor(() => expect(polls).toHaveLength(1))
    polls[0].reject(new Error('404: {"detail":"Not Found"}'))
    await flush()

    showWindow()
    await flush()
    expect(polls).toHaveLength(1)
  })

  it('rethrows an answer the gateway refused for a reason other than a gone wait', async () => {
    const { store } = await load()

    store.$toolhostStatus.set(RUNNING)
    await vi.waitFor(() => expect(polls).toHaveLength(1))
    polls[0].resolve({ prompts: [row('p1')] })
    await vi.waitFor(() => expect(store.$toolhostPrompts.get()).toHaveLength(1))

    answerResult = async () => {
      throw new Error('410: {"detail":"device is offline"}')
    }

    await expect(store.answerToolhostPrompt('p1', 'x')).rejects.toThrow('410')
  })
})
