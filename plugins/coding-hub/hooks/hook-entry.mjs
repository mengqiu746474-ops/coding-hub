#!/usr/bin/env node
/**
 * Cross-OS, multi-host hook launcher for Coding Hub.
 * Works identically under cmd /c (Windows) and sh -c (macOS/Linux/WSL).
 * Guarantees a valid `{}` JSON response for Antigravity and zero blocking on errors.
 */
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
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
let parsedInput = null;
try {
  parsedInput = raw && raw.length > 0 ? JSON.parse(raw.toString('utf8')) : null;
} catch {
  parsedInput = null;
}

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

function readCustomModelsStore() {
  const candidates = [];
  if (process.env.CODING_HUB_ROOT && process.env.CODING_HUB_ROOT.trim()) {
    candidates.push(resolve(process.env.CODING_HUB_ROOT.trim(), 'custom-models.json'));
  }
  const locFile = resolve(here, '..', 'hub-location.json');
  if (existsSync(locFile)) {
    try {
      const loc = JSON.parse(readFileSync(locFile, 'utf8'));
      if (loc && typeof loc.hubRoot === 'string' && loc.hubRoot.trim()) {
        candidates.push(resolve(loc.hubRoot.trim(), 'custom-models.json'));
      }
    } catch {
      // ignore invalid hub-location.json
    }
  }
  for (const cfgPath of candidates) {
    if (!existsSync(cfgPath)) continue;
    try {
      return JSON.parse(readFileSync(cfgPath, 'utf8'));
    } catch {
      // ignore invalid custom-models.json
    }
  }
  return null;
}

function getForceRoutingMode(store) {
  const envMode = process.env.CODING_HUB_FORCE_ROUTING_MODE;
  if (typeof envMode === 'string' && envMode.trim() !== '') {
    const norm = envMode.trim().toLowerCase();
    if (['off', 'light', 'strict'].includes(norm)) return norm;
  }
  const envRaw = process.env.CODING_HUB_FORCE_ROUTING;
  if (typeof envRaw === 'string' && envRaw.trim() !== '') {
    const norm = envRaw.trim().toLowerCase();
    if (['0', 'false', 'off', 'no'].includes(norm)) return 'off';
    if (['1', 'true', 'on', 'yes'].includes(norm)) return 'light';
  }
  const mode = store?.splitPolicy?.forceRoutingMode;
  if (typeof mode === 'string' && ['off', 'light', 'strict'].includes(mode.trim().toLowerCase())) {
    return mode.trim().toLowerCase();
  }
  const legacyBool = store?.splitPolicy?.forceRouting;
  if (typeof legacyBool === 'boolean') {
    return legacyBool ? 'light' : 'off';
  }
  return 'light';
}

function hasEnabledExternalPool(store) {
  if (!store || typeof store !== 'object') return false;
  const providers = Array.isArray(store.providers) ? store.providers : [];
  return providers.some(p => p && p.enabled !== false && Array.isArray(p.models) && p.models.length > 0);
}

function currentTurnUsedExternalRouting(transcriptPath) {
  if (!transcriptPath || typeof transcriptPath !== 'string' || !existsSync(transcriptPath)) {
    return false;
  }
  try {
    const text = readFileSync(transcriptPath, 'utf8');
    const tail = text.length > 262144 ? text.slice(-262144) : text;
    const marker = '"type":"USER_INPUT"';
    const lastIdx = tail.lastIndexOf(marker);
    const turnSlice = lastIdx >= 0 ? tail.slice(lastIdx) : tail;
    return (
      turnSlice.includes('coding_hub_route') ||
      turnSlice.includes('coding_hub_execute') ||
      turnSlice.includes('team-runner.py')
    );
  } catch {
    return false;
  }
}

if (wantJsonOut) {
  const store = readCustomModelsStore();
  const mode = getForceRoutingMode(store);
  const eventName = parsedInput?.hookEventName;

  if (eventName === 'PreInvocation' && Number(parsedInput?.invocationNum) === 0 && mode !== 'off') {
    const userInput = typeof parsedInput?.lastUserInput === 'string' ? parsedInput.lastUserInput.trim() : '';
    if (userInput.length > 0) {
      const msg =
        mode === 'strict'
          ? '【重度强制任务路由已开启】除非工作台外接/自定义模型池连续无响应或不可用，否则严禁跳过外接模型池直接包办或用原生 invoke_subagent（本地模型）替代！本轮必须先调用 coding_hub_route 获取角色路由，再通过 coding_hub_execute 或 team.py 派发给外接模型池执行（invoke_subagent 仅放行 browser 浏览器子代理，或在已调用 coding_hub_route/coding_hub_execute 后放行）。'
          : '【轻度强制任务路由已开启】除非工作台外接/自定义模型池连续无响应或不可用，否则本轮所有可拆分的分析、编码、修改、排障、文档与审查任务，严禁由当前主对话模型直接包办：必须先调用 coding_hub_route 获取角色路由，再按任务拆分给对应模型执行（coding_hub_execute / team.py；需本机交互操作时配合对应档位 invoke_subagent），主模型仅负责目标理解、任务拆分、集成与最终验收。';
      process.stdout.write(`${JSON.stringify({ injectSteps: [{ systemMessage: { systemMessage: msg } }] })}\n`);
      process.exit(0);
    }
  }

  if (eventName === 'PreToolUse' && parsedInput?.toolCall?.name === 'invoke_subagent' && mode === 'strict') {
    const typeName = String(parsedInput?.toolCall?.args?.TypeName || '').trim().toLowerCase();
    if (
      typeName !== 'browser' &&
      hasEnabledExternalPool(store) &&
      !currentTurnUsedExternalRouting(parsedInput?.transcriptPath)
    ) {
      process.stdout.write(
        `${JSON.stringify({
          decision: 'deny',
          reason:
            '【重度强制路由拦截】当前已开启重度强制路由且外接模型池可用。禁止在未调用 coding_hub_route / coding_hub_execute 的情况下直接调用原生 invoke_subagent（会退回本地模型）！请先调用 coding_hub_route 并使用 coding_hub_execute 或 team.py 派发给外接模型池（仅 browser 子代理可直接放行）。',
        })}\n`
      );
      process.exit(0);
    }
  }

  process.stdout.write('{}\n');
}
process.exit(0);
