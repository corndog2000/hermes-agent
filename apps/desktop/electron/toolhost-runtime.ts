/**
 * toolhost-runtime.ts
 *
 * Resolves the interpreter + import closure for the ToolHost child
 * (`python -m toolhost`). Two rungs, one ladder: the bundled payload python
 * (packaged installs), else a source checkout's own virtualenv (dev /
 * CLI-installed roots). Dependency-free (no electron import) so main.ts injects
 * its own root ladder and the resolver is unit-testable.
 *
 * PYTHONPATH always ends up [core code, deps, plugin dir] in some order that
 * keeps `toolhost` and the built-in tool modules importable; the plugin dir
 * ships in-tree at `plugins/local-run` under the same root as the core.
 */

import path from 'node:path'

import { directoryExists, fileExists } from './fs-probes'
import { bundledPayload, type PayloadInfo, payloadPythonPath } from './payload-backend'
import { resolveSourcePython } from './source-python'

export interface ToolhostRuntime {
  command: string
  args: string[]
  env: Record<string, string>
  label: string
}

export interface ToolhostRuntimeDeps {
  /** process.env, for the `HERMES_DESKTOP_PYTHON` developer override. */
  env?: NodeJS.ProcessEnv
  /** Probed only when the install stamp says 'bundled' (null in dev/test). */
  resourcesPath?: string
  resolvePayload?: (resourcesPath: string) => PayloadInfo | null
  /** Source roots in precedence order; main.ts exposes its own ladder here. */
  sourceRoots?: () => string[]
  isSourceRoot?: (root: string) => boolean
  fileExists?: (candidate: string) => boolean
  directoryExists?: (candidate: string) => boolean
  isWindows?: boolean
}

const pluginDirFor = (root: string) => path.join(root, 'plugins', 'local-run')

function defaultIsSourceRoot(
  root: string,
  directoryExists: (candidate: string) => boolean,
  fileExists: (candidate: string) => boolean
): boolean {
  return directoryExists(root) && fileExists(path.join(root, 'hermes_cli', 'main.py'))
}

/**
 * The first checkout root that carries both a Hermes source tree and its own
 * interpreter. Never a PATH python (`resolveSourcePython`'s refusal).
 */
export function resolveCheckoutRuntime(
  roots: readonly string[],
  {
    override,
    isWindows = process.platform === 'win32',
    fileExists: exists = fileExists,
    directoryExists: dirExists = directoryExists,
    isSourceRoot
  }: {
    override?: string
    isWindows?: boolean
    fileExists?: (candidate: string) => boolean
    directoryExists?: (candidate: string) => boolean
    isSourceRoot?: (root: string) => boolean
  } = {}
): null | { python: string; root: string } {
  for (const root of roots) {
    const isRoot = isSourceRoot ?? ((candidate: string) => defaultIsSourceRoot(candidate, dirExists, exists))

    if (!isRoot(root)) {
      continue
    }

    const python = resolveSourcePython(root, { fileExists: exists, isWindows, override })

    if (python) {
      return { python, root }
    }
  }

  return null
}

/**
 * The ToolHost runtime, or null when this machine has no Hermes python at all
 * (the supervisor then sits in status 'unconfigured').
 */
export async function resolveToolhostRuntime(deps: ToolhostRuntimeDeps): Promise<ToolhostRuntime | null> {
  const resolvePayload = deps.resolvePayload ?? (resourcesPath => bundledPayload(resourcesPath))
  const payload = resolvePayload(deps.resourcesPath ?? process.resourcesPath)

  if (payload) {
    // Bundled: the payload python with the bundled core first, then the venv's
    // dependencies, then the in-tree plugin package.
    return {
      args: ['-m', 'toolhost'],
      command: payload.storePython,
      env: {
        PYTHONPATH: [payloadPythonPath(payload), pluginDirFor(payload.repoDir)].join(path.delimiter)
      },
      label: `bundled payload toolhost at ${payload.root}`
    }
  }

  const checkout = resolveCheckoutRuntime((deps.sourceRoots ?? (() => []))(), {
    directoryExists: deps.directoryExists,
    fileExists: deps.fileExists,
    isSourceRoot: deps.isSourceRoot,
    isWindows: deps.isWindows,
    override: deps.env?.HERMES_DESKTOP_PYTHON
  })

  if (!checkout) {
    return null
  }

  // Checkout: the venv python already imports its own site-packages, so the
  // plugin dir goes first and the repo root makes `tools.*` importable.
  return {
    args: ['-m', 'toolhost'],
    command: checkout.python,
    env: {
      PYTHONPATH: [pluginDirFor(checkout.root), checkout.root].join(path.delimiter)
    },
    label: `checkout toolhost at ${checkout.root}`
  }
}
