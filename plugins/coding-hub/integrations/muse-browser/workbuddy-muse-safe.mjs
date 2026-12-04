#!/usr/bin/env node
/**
 * Restricted WorkBuddy stdio MCP entrypoint for the local Muse browser driver.
 * This process intentionally has no HTTP listener and attaches to the explicitly
 * configured, already-running browser. It never launches a second browser.
 */
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { z } from 'zod'

// Set driver configuration before importing its singleton. MUSE_CDP must point
// to the user's already-running browser; ordinary tools never launch Chrome.
process.env.MUSE_SHIM_PORT = '0'
process.env.MUSE_URL = 'https://muse.ai/'

const MAX_PROMPT_CHARS = 12000
const DEFAULT_TIMEOUT_SEC = 240
const MAX_TIMEOUT_SEC = 600
const URL_OR_PATH = /(?:https?:\/\/|\bwww\.|(?:^|\s)(?:[A-Za-z]:\\|\\\\|\/home\/|\/mnt\/|\/tmp\/|file:\/\/))/i

export function validateSafePrompt(prompt) {
  if (typeof prompt !== 'string' || !prompt.trim()) throw new Error('prompt must be a non-empty string')
  if (prompt.length > MAX_PROMPT_CHARS) throw new Error(`prompt exceeds ${MAX_PROMPT_CHARS} characters`)
  if (URL_OR_PATH.test(prompt)) throw new Error('URLs and filesystem paths are not accepted by this tool')
  return prompt
}

export function buildSafeServer(driver) {
  const server = new McpServer({ name: 'muse-workbuddy-safe', version: '1.0.0' })
  const noArgs = z.object({}).strict()

  server.registerTool('muse_status', {
    title: 'Muse login status',
    description: 'Show whether the existing Muse tab is attached, signed in, and ready for chat. Never launches a browser.',
    inputSchema: noArgs,
  }, async () => {
    const state = await driver.status()
    return { content: [{ type: 'text', text: JSON.stringify({
      browserRunning: Boolean(state.browserRunning),
      loggedIn: Boolean(state.loggedIn),
      composerReady: Boolean(state.composerReady),
      headless: Boolean(state.headless),
    }) }] }
  })

  server.registerTool('muse_login', {
    title: 'Check Muse sign-in',
    description: 'Wait for sign-in in the existing Muse tab. Never opens, refreshes, or navigates a browser. No credentials are accepted by this tool.',
    inputSchema: z.object({ timeout_sec: z.number().int().min(1).max(MAX_TIMEOUT_SEC).optional() }).strict(),
  }, async ({ timeout_sec }) => {
    const result = await driver.login((timeout_sec ?? 300) * 1000)
    return { content: [{ type: 'text', text: JSON.stringify({ loggedIn: Boolean(result.loggedIn), hint: result.hint }) }] }
  })

  server.registerTool('muse_new_chat_text', {
    title: 'Send text in a new Muse chat',
    description: 'Start a fresh Muse conversation and send plain text only. File paths, URLs, chat selection, attachments, and history access are not supported.',
    inputSchema: z.object({
      prompt: z.string().min(1).max(MAX_PROMPT_CHARS),
      timeout_sec: z.number().int().min(1).max(MAX_TIMEOUT_SEC).optional(),
    }).strict(),
  }, async ({ prompt, timeout_sec }) => {
    const safePrompt = validateSafePrompt(prompt)
    const result = await driver.chat(safePrompt, {
      timeoutMs: (timeout_sec ?? DEFAULT_TIMEOUT_SEC) * 1000,
      newThread: true,
    })
    return { content: [{ type: 'text', text: JSON.stringify({
      reply: result.reply ?? '',
      ...(result.error ? { error: result.error } : {}),
      ...(result.timedOut ? { timedOut: true } : {}),
    }) }] }
  })

  return server
}

export async function startSafeServer(driver) {
  const server = buildSafeServer(driver)
  await server.connect(new StdioServerTransport())
  return server
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { driver } = await import('./muse-driver.mjs')
  const server = await startSafeServer(driver)
  const shutdown = async () => {
    try { await driver.close() } catch { /* browser may never have been launched */ }
    try { await server.close() } catch { /* transport may already be closed */ }
    process.exit(0)
  }
  process.once('SIGINT', shutdown)
  process.once('SIGTERM', shutdown)
}
