#!/usr/bin/env node
/**
 * Cross-OS, multi-host hook launcher for Coding Hub.
 * Works identically under cmd /c (Windows) and sh -c (macOS/Linux/WSL).
 * Guarantees a valid `{}` JSON response for Antigravity and zero blocking on errors.
 */
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const MAX_BYTES = 1_000_000;
const args = process.argv.slice(2);
const hostIdx = args.indexOf('--host');
const requestedHost = hostIdx >= 0 && args[hostIdx + 1] ? args[hostIdx + 1] : 'auto';
const here = dirname(fileURLToPath(import.meta.url));
const adapter = resolve(here, 'record_native.py');

function readStdin(limit) {
  return new Promise(resolvePromise => {
    const chunks = [];
    let total = 0;
    let settled = false;
    const finish = val => {
      if (!settled) {
        settled = true;
        resolvePromise(val);
      }
    };
    process.stdin.on('data', chunk => {
      if (settled) return;
      total += chunk.length;
      if (total > limit) {
        finish(null);
        return;
      }
      chunks.push(chunk);
    });
    process.stdin.on('end', () => finish(Buffer.concat(chunks)));
    process.stdin.on('error', () => finish(null));
    if (process.stdin.readableEnded) {
      finish(Buffer.concat(chunks));
    }
  });
}

function findPythonCandidates() {
  const candidates = [];
  if (process.env.CODING_HUB_PYTHON) {
    candidates.push({ cmd: process.env.CODING_HUB_PYTHON, prefix: [] });
  }
  if (process.platform === 'win32') {
    const pathDirs = (process.env.PATH || '').split(';').filter(Boolean);
    for (const dir of pathDirs) {
      // Skip Microsoft Store alias stubs that exit 9009/49 with stderr prompts.
      if (dir.toLowerCase().includes('windowsapps')) continue;
      for (const name of ['python.exe', 'python3.exe']) {
        const full = join(dir, name);
        if (existsSync(full)) candidates.push({ cmd: full, prefix: [] });
      }
    }
    candidates.push({ cmd: 'python', prefix: [] });
    candidates.push({ cmd: 'py', prefix: ['-3'] });
  } else {
    candidates.push({ cmd: 'python3', prefix: [] });
    candidates.push({ cmd: 'python', prefix: [] });
  }
  return candidates;
}

function isAntigravity(rawBuffer) {
  if (requestedHost === 'antigravity') return true;
  if (requestedHost !== 'auto') return false;
  try {
    const text = rawBuffer ? rawBuffer.toString('utf8') : '';
    const parsed = JSON.parse(text || '{}');
    if (parsed && typeof parsed === 'object') {
      if ('hookEventName' in parsed || 'conversationId' in parsed || 'workspacePaths' in parsed) return true;
      if ('hook_event_name' in parsed) return false;
    }
  } catch {
    // ignore malformed json
  }
  return Boolean(process.env.ANTIGRAVITY_CONVERSATION_ID || process.env.ANTIGRAVITY_LS_ADDRESS);
}

const raw = await readStdin(MAX_BYTES);
const wantJsonOut = isAntigravity(raw);

if (raw && raw.length > 0 && existsSync(adapter)) {
  for (const { cmd, prefix } of findPythonCandidates()) {
    try {
      const res = spawnSync(
        cmd,
        [...prefix, '-B', adapter, '--host', requestedHost],
        {
          input: raw,
          stdio: ['pipe', 'ignore', 'ignore'],
          timeout: 3500,
          windowsHide: true,
        }
      );
      if (!res.error && res.status === 0) break;
    } catch {
      // Try next candidate; telemetry must never fail the agent loop.
    }
  }
}

if (wantJsonOut) {
  process.stdout.write('{}\n');
}
process.exit(0);
