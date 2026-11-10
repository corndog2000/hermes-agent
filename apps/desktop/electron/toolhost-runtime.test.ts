import path from 'node:path'

import { describe, expect, it, vi } from 'vitest'

import type { PayloadInfo } from './payload-backend'
import { resolveCheckoutRuntime, resolveToolhostRuntime } from './toolhost-runtime'

const PAYLOAD: PayloadInfo = {
  commands: { hermes: 'bin/hermes' },
  repoDir: '/opt/app/resources/agent-payload/repo',
  root: '/opt/app/resources/agent-payload',
  shim: '/opt/app/resources/agent-payload/bin/hermes',
  sitePackages: '/opt/app/resources/agent-payload/venv/lib/python3.12/site-packages',
  storePython: '/opt/app/resources/agent-payload/venv/bin/python',
  toolsDir: '/opt/app/resources/agent-payload/repo/tools'
}

const payloadDeps = {
  directoryExists: () => false,
  fileExists: (candidate: string) => candidate.endsWith(path.join('root', '.venv', 'bin', 'python')),
  resolvePayload: () => PAYLOAD,
  resourcesPath: '/opt/app/resources',
  sourceRoots: () => []
}

describe('resolveToolhostRuntime', () => {
  it('runs the bundled payload python against core + deps + the in-tree plugin dir', async () => {
    const runtime = await resolveToolhostRuntime(payloadDeps)

    expect(runtime).not.toBeNull()
    expect(runtime!.command).toBe(PAYLOAD.storePython)
    expect(runtime!.args).toEqual(['-m', 'toolhost'])
    expect(runtime!.env.PYTHONPATH).toBe(
      [PAYLOAD.repoDir, PAYLOAD.sitePackages, path.join(PAYLOAD.repoDir, 'plugins', 'local-run')].join(path.delimiter)
    )
    expect(runtime!.label).toContain('bundled payload')
  })

  it('falls to the checkout ladder when the install ships no bundle', async () => {
    const root = '/home/dev/hermes-agent'

    const runtime = await resolveToolhostRuntime({
      directoryExists: candidate => candidate === root,
      fileExists: candidate => candidate === path.join(root, 'hermes_cli', 'main.py') || candidate === path.join(root, '.venv', 'bin', 'python'),
      isWindows: false,
      resolvePayload: () => null,
      resourcesPath: '/opt/app/resources',
      sourceRoots: () => [root]
    })

    expect(runtime).not.toBeNull()
    expect(runtime!.command).toBe(path.join(root, '.venv', 'bin', 'python'))
    expect(runtime!.args).toEqual(['-m', 'toolhost'])
    expect(runtime!.env.PYTHONPATH).toBe(
      [path.join(root, 'plugins', 'local-run'), root].join(path.delimiter)
    )
  })

  it('reports no runtime (null → unconfigured) when neither rung has a python', async () => {
    const runtime = await resolveToolhostRuntime({
      directoryExists: () => false,
      fileExists: () => false,
      resolvePayload: () => null,
      resourcesPath: '/opt/app/resources',
      sourceRoots: () => ['/nowhere']
    })

    expect(runtime).toBeNull()
  })

  it('honours the HERMES_DESKTOP_PYTHON override on the checkout rung', async () => {
    const root = '/home/dev/worktree'
    const override = '/opt/custom/python'

    const runtime = await resolveToolhostRuntime({
      directoryExists: candidate => candidate === root,
      env: { HERMES_DESKTOP_PYTHON: override },
      fileExists: candidate => candidate === path.join(root, 'hermes_cli', 'main.py') || candidate === override,
      isWindows: false,
      resolvePayload: () => null,
      resourcesPath: '/opt/app/resources',
      sourceRoots: () => [root]
    })

    expect(runtime!.command).toBe(override)
  })
})

describe('resolveCheckoutRuntime', () => {
  it('picks the first source root that has its own interpreter', () => {
    const roots = ['/nope', '/good']

    const exists = vi.fn(
      (candidate: string) =>
        candidate === path.join('/good', 'hermes_cli', 'main.py') || candidate === path.join('/good', '.venv', 'bin', 'python')
    )

    const resolved = resolveCheckoutRuntime(roots, {
      directoryExists: candidate => candidate === '/good',
      fileExists: exists,
      isWindows: false
    })

    expect(resolved).toEqual({ python: path.join('/good', '.venv', 'bin', 'python'), root: '/good' })
  })

  it('skips a source root whose venv is missing (never a PATH python)', () => {
    const resolved = resolveCheckoutRuntime(['/source-without-venv'], {
      directoryExists: candidate => candidate === '/source-without-venv',
      fileExists: candidate => candidate === path.join('/source-without-venv', 'hermes_cli', 'main.py'),
      isWindows: false
    })

    expect(resolved).toBeNull()
  })
})
