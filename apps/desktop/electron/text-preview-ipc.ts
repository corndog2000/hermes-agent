/**
 * text-preview-ipc.ts
 *
 * The renderer's two full-source read doors. `hermes:readFileText` is the
 * *preview* read: capped, truncated at TEXT_PREVIEW_MAX_BYTES, and classified so
 * the preview pane knows whether to highlight, render or refuse.
 * `hermes:readPluginSource` is the runtime desktop-plugin door, which needs the
 * WHOLE file (a half-evaluated plugin is worse than a failed one), so it gets its
 * own generous cap and a hard EFBIG instead of truncation.
 *
 * The classification (ext→language table, binary sniff, preview cap) lives here
 * because main's preview metadata and these handlers must agree on it.
 */

import fs from 'node:fs'
import path from 'node:path'

import {
  isMissingFileError,
  missingFileResult,
  resolveReadableFileForIpc,
  TEXT_PREVIEW_SOURCE_MAX_BYTES
} from './hardening'
import { resolveIpcFileReadPath } from './local-read-path'

interface IpcMainHandleLike {
  handle(channel: string, listener: (event: unknown, ...args: unknown[]) => unknown): void
}

export const TEXT_PREVIEW_MAX_BYTES = 512 * 1024

export const PREVIEW_LANGUAGE_BY_EXT = {
  '.c': 'c',
  '.conf': 'ini',
  '.cpp': 'cpp',
  '.css': 'css',
  '.csv': 'csv',
  '.go': 'go',
  '.graphql': 'graphql',
  '.h': 'c',
  '.hpp': 'cpp',
  '.html': 'html',
  '.java': 'java',
  '.js': 'javascript',
  '.json': 'json',
  '.jsx': 'jsx',
  '.kt': 'kotlin',
  '.lua': 'lua',
  '.md': 'markdown',
  '.mjs': 'javascript',
  '.py': 'python',
  '.rb': 'ruby',
  '.rs': 'rust',
  '.sh': 'shell',
  '.sql': 'sql',
  '.svg': 'xml',
  '.toml': 'toml',
  '.ts': 'typescript',
  '.tsx': 'tsx',
  '.txt': 'text',
  '.xml': 'xml',
  '.yaml': 'yaml',
  '.yml': 'yaml',
  '.zsh': 'shell'
}

export function looksBinary(buffer) {
  if (!buffer.length) {
    return false
  }

  let suspicious = 0

  for (const byte of buffer) {
    if (byte === 0) {
      return true
    }

    // Allow common whitespace controls: tab, LF, CR.
    if (byte < 32 && byte !== 9 && byte !== 10 && byte !== 13) {
      suspicious += 1
    }
  }

  return suspicious / buffer.length > 0.12
}

// Runtime desktop plugins load their FULL source through this door.
// `hermes:readFileText` is the *preview* read and silently truncates at
// TEXT_PREVIEW_MAX_BYTES (512 KiB) — for a plugin that means evaluating half a
// file. Dedicated generous cap, full read, and a hard EFBIG (via maxBytes)
// instead of truncation when the source exceeds it.
const PLUGIN_SOURCE_MAX_BYTES = 16 * 1024 * 1024

export interface TextPreviewIpcDeps {
  /** main's extension→media-type table, shared with the image/stream reads. */
  mimeTypeForPath: (filePath: string) => string
}

export function registerTextPreviewIpc(ipcMain: IpcMainHandleLike, { mimeTypeForPath }: TextPreviewIpcDeps): void {
  ipcMain.handle('hermes:readFileText', async (_event, filePath) => {
    try {
      const { resolvedPath, stat } = await resolveReadableFileForIpc(resolveIpcFileReadPath(filePath), {
        maxBytes: TEXT_PREVIEW_SOURCE_MAX_BYTES,
        purpose: 'Text preview'
      })

      const ext = path.extname(resolvedPath).toLowerCase()
      const handle = await fs.promises.open(resolvedPath, 'r')
      const bytesToRead = Math.min(stat.size, TEXT_PREVIEW_MAX_BYTES)

      try {
        const buffer = Buffer.alloc(bytesToRead)
        const { bytesRead } = await handle.read(buffer, 0, bytesToRead, 0)

        return {
          binary: looksBinary(buffer.subarray(0, Math.min(bytesRead, 4096))),
          byteSize: stat.size,
          language: PREVIEW_LANGUAGE_BY_EXT[ext] || 'text',
          mimeType: mimeTypeForPath(resolvedPath),
          path: resolvedPath,
          text: buffer.subarray(0, bytesRead).toString('utf8'),
          truncated: stat.size > TEXT_PREVIEW_MAX_BYTES
        }
      } finally {
        await handle.close()
      }
    } catch (error) {
      // A preview probing a file that is gone (deleted, moved, or cleared from
      // /tmp since the tab/transcript reference was written) is an expected
      // outcome. Return a structured error instead of rejecting — Electron logs
      // every rejected handler with a stack trace even though the renderer shows
      // "preview unavailable" either way.
      if (isMissingFileError(error)) {
        return missingFileResult(filePath, error)
      }

      throw error
    }
  })

  ipcMain.handle('hermes:readPluginSource', async (_event: unknown, filePath: unknown) => {
    const { resolvedPath, stat } = await resolveReadableFileForIpc(filePath, {
      maxBytes: PLUGIN_SOURCE_MAX_BYTES,
      purpose: 'Plugin source'
    })

    return {
      byteSize: stat.size,
      path: resolvedPath,
      text: await fs.promises.readFile(resolvedPath, 'utf8'),
      truncated: false
    }
  })
}
