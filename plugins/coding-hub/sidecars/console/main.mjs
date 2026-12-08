import http from 'node:http';
import { spawn } from 'node:child_process';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const filename = fileURLToPath(import.meta.url);
const loopback = '127.0.0.1';
const controller = path.join('skills', 'task-model-routing', 'scripts', 'control_center.py');

export function resolvePluginRoot() {
  return path.resolve(path.dirname(filename), '../..');
}

function isFile(name) {
  try { return fs.statSync(name).isFile(); } catch { return false; }
}

export function resolveHubRoot() {
  const plugin = resolvePluginRoot();
  const valid = root => typeof root === 'string' && root.trim() && isFile(path.join(root, controller));
  const override = process.env.CODING_HUB_ROOT;
  if (valid(override)) return path.resolve(override);
  let configured;
  try {
    configured = JSON.parse(fs.readFileSync(path.join(plugin, 'hub-location.json'), 'utf8'))?.hubRoot;
  } catch { /* Missing or stale installation metadata: try the checkout layout. */ }
  if (typeof configured === 'string' && configured.trim()) {
    const root = path.resolve(plugin, configured);
    if (valid(root)) return root;
  }
  const fallback = path.resolve(plugin, '../..');
  if (valid(fallback)) return fallback;
  throw new Error(`Cannot locate ${controller}; set CODING_HUB_ROOT to the hub directory`);
}

export function findPreloadJs(env = process.env) {
  for (const base of [env.ANTIGRAVITY_APP_DATA_DIR, path.join(os.homedir(), '.gemini', 'antigravity')]) {
    if (!base) continue;
    try {
      return fs.readFileSync(path.join(base, 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'), 'utf8');
    } catch { /* Try the next SDK installation. */ }
  }
  return '';
}

const SIDECAR_BRIDGE_SNIPPET = `<script src="/preload.js"></script><script>(function(){
window.__CODING_HUB_SIDECAR_BRIDGE__ = true;
var origFetch = window.fetch;
function sidecarTok(){
  var cfg = window.__ANTIGRAVITY_SIDECAR_CONFIG__;
  if (cfg && typeof cfg.token === 'string' && cfg.token) return cfg.token;
  var raw = window.__ANTIGRAVITY_SIDECAR_SEARCH__ || location.search || '';
  if (raw && raw.charAt(0) !== '?') raw = '?' + raw;
  return new URLSearchParams(raw).get('token') || '';
}
window.fetch = function(input, init){
  var tok = sidecarTok();
  var urlStr = typeof input === 'string' ? input : (input && input.url) || '';
  if (tok && urlStr.indexOf('/api/') !== -1) {
    var nextInit = Object.assign({}, init || {});
    var headers = new Headers((init && init.headers) || {});
    if (!headers.has('X-Sidecar-Token')) headers.set('X-Sidecar-Token', tok);
    nextInit.headers = headers;
    return origFetch.call(this, input, nextInit);
  }
  return origFetch.call(this, input, init);
};
})();</script>`;

export function injectSidecarHtml(html) {
  if (html.includes('__CODING_HUB_SIDECAR_BRIDGE__')) return html;
  return html.replace(/<\/head>/i, `${SIDECAR_BRIDGE_SNIPPET}$&`);
}

export function tokensMatch(provided, expected) {
  if (typeof provided !== 'string' || typeof expected !== 'string') return false;
  const a = Buffer.from(provided, 'utf8');
  const b = Buffer.from(expected, 'utf8');
  return a.length === b.length && timingSafeEqual(a, b);
}

export function resolvePython() {
  const win = process.platform === 'win32';
  const override = process.env.CODING_HUB_PYTHON?.trim();
  const names = override ? [override] : win ? ['python.exe', 'python3.exe', 'py.exe'] : ['python3', 'python'];
  const dirs = (process.env.PATH || '').split(path.delimiter)
    .map(dir => win ? dir.replace(/^"(.*)"$/, '$1') : dir).filter(dir => path.isAbsolute(dir));
  for (let name of names) {
    if (win && /^py(?:\.exe)?\s+-3$/i.test(name)) name = 'py.exe';
    if (win && !path.extname(name)) name += '.exe';
    if (win && path.extname(name).toLowerCase() !== '.exe') continue;
    const candidates = path.basename(name) !== name || path.isAbsolute(name)
      ? [path.resolve(name)] : dirs.map(dir => path.join(dir, name));
    for (const candidate of candidates) {
      try {
        if (win && /(?:^|[\\/])WindowsApps(?:[\\/]|$)/i.test(candidate)) continue;
        if (!isFile(candidate)) continue;
        if (win && /(?:^|[\\/])WindowsApps(?:[\\/]|$)/i.test(fs.realpathSync(candidate))) continue;
        fs.accessSync(candidate, win ? fs.constants.F_OK : fs.constants.X_OK);
        const args = win && /^py\.exe$/i.test(path.basename(candidate)) ? ['-3'] : [];
        return { command: candidate, args };
      } catch { /* Not executable or no longer present. */ }
    }
  }
  throw new Error('Cannot find a Python executable; check CODING_HUB_PYTHON and PATH');
}

function listen(server, port) {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, loopback, () => {
      server.off('error', reject);
      resolve();
    });
  });
}

async function ephemeralPort() {
  const probe = net.createServer();
  await listen(probe, 0);
  const { port } = probe.address();
  await new Promise((resolve, reject) => probe.close(err => err ? reject(err) : resolve()));
  return port;
}

function checkHealthz(port, timeout) {
  return new Promise(resolve => {
    const req = http.get({ host: loopback, port, path: '/healthz', agent: false }, res => {
      resolve(res.statusCode === 200);
      res.destroy();
    });
    const timer = setTimeout(() => req.destroy(), Math.max(200, timeout));
    req.on('error', () => resolve(false));
    req.on('close', () => clearTimeout(timer));
  });
}

const staticPaths = new Set(['/', '/index.html', '/preload.js']);
const hopHeaders = ['connection', 'proxy-connection', 'keep-alive', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade'];
function endToEnd(headers) {
  const copy = { ...headers };
  const named = String(headers.connection || '').toLowerCase().split(',').map(s => s.trim());
  for (const key of [...hopHeaders, ...named]) delete copy[key];
  return copy;
}

function reply(res, status, error) {
  if (res.destroyed || res.writableEnded) return;
  if (res.headersSent) { res.destroy(); return; }
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  res.end(JSON.stringify({ error }));
}

export function createProxy(port, backendToken, sidecarToken, preload) {
  return http.createServer((req, res) => {
    let url;
    try {
      if (!req.url || !req.url.startsWith('/') || req.url.startsWith('//')) throw new Error();
      url = new URL(req.url, `http://${loopback}`);
      if (url.host !== loopback || url.pathname.startsWith('//')) throw new Error();
    } catch { return reply(res, 400, 'invalid request target'); }
    const get = req.method === 'GET';
    const publicGet = get && (staticPaths.has(url.pathname) || /^\/assets\/(?:[\w.-]+\/)*[\w.-]+$/.test(url.pathname));
    if (sidecarToken && !publicGet && !tokensMatch(req.headers['x-sidecar-token'], sidecarToken)
        && !tokensMatch(url.searchParams.get('token'), sidecarToken)) {
      return reply(res, 401, 'unauthorized');
    }
    if (get && url.pathname === '/preload.js') {
      res.writeHead(200, { 'content-type': 'application/javascript; charset=utf-8', 'cache-control': 'no-store' });
      return res.end(preload);
    }
    if (get && url.pathname === '/api/bootstrap') {
      const body = JSON.stringify({ token: 'sidecar-session' });
      res.writeHead(200, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
      return res.end(body);
    }
    if (url.searchParams.has('token')) url.searchParams.delete('token');
    const headers = endToEnd(req.headers);
    for (const name of ['host', 'origin', 'x-sidecar-token', 'x-coding-hub-token', 'referer', 'expect']) delete headers[name];
    headers['X-Coding-Hub-Token'] = backendToken;
    headers['accept-encoding'] = 'identity';
    const upstream = http.request({ host: loopback, port, method: req.method,
      path: url.pathname + url.search, headers }, async incoming => {
      try {
        const out = endToEnd(incoming.headers);
        const status = incoming.statusCode;
        if (req.method !== 'HEAD' && status !== 304 && status !== 204 && /^text\/html(?:\s*;|$)/i.test(out['content-type'] || '')) {
          if (status === 206 || (out['content-encoding'] && out['content-encoding'] !== 'identity')) {
            throw new Error('Cannot transform partial or encoded HTML');
          }
          const chunks = [];
          let size = 0;
          for await (const chunk of incoming) {
            size += chunk.length;
            if (size > 16 * 1024 * 1024) throw new Error('HTML exceeds transform limit');
            chunks.push(chunk);
          }
          const body = Buffer.from(injectSidecarHtml(Buffer.concat(chunks, size).toString('utf8')));
          for (const key of ['etag', 'last-modified', 'accept-ranges', 'content-md5', 'digest']) delete out[key];
          out['content-length'] = body.length;
          res.writeHead(status, out);
          res.end(body);
        } else {
          incoming.on('error', () => reply(res, 502, 'backend response interrupted'));
          res.writeHead(status, out);
          incoming.pipe(res);
        }
      } catch {
        incoming.destroy();
        reply(res, 502, 'invalid backend response');
      }
    });
    upstream.on('error', () => reply(res, 502, 'backend unavailable'));
    req.on('error', () => upstream.destroy());
    res.on('close', () => { if (!res.writableFinished) upstream.destroy(); });
    req.pipe(upstream);
  });
}

async function main() {
  const hubRoot = resolveHubRoot();
  const preload = findPreloadJs(process.env);
  if (process.argv.slice(2).includes('--self-test')) {
    console.log(JSON.stringify({ ok: true, hubRoot, preloadFound: Boolean(preload) }));
    return;
  }
  const rawPort = process.env.ANTIGRAVITY_SIDECAR_WEB_PORT;
  const publicPort = Number(rawPort !== undefined && rawPort !== '' ? rawPort : 8768);
  if (!Number.isInteger(publicPort) || publicPort < 0 || publicPort > 65535) throw new Error('Invalid sidecar port');
  const backendToken = randomBytes(24).toString('hex');
  const backendPort = await ephemeralPort();
  const python = resolvePython();
  const backendProc = spawn(
    python.command,
    [...python.args, '-B', path.join(hubRoot, controller), '--host', loopback, '--port', String(backendPort), '--no-publish-location'],
    {
      env: {
        ...process.env,
        CODING_HUB_TOKEN: backendToken,
        CODING_HUB_LIVE_HOST_REFRESH: '1',
        PYTHONIOENCODING: 'utf-8',
      },
      cwd: hubRoot, windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'],
    },
  );
  backendProc.stderr.setEncoding('utf8').on('data', text => console.error('%s', text.trimEnd()));
  let server;
  let stopping = false;
  const alive = () => backendProc.pid && backendProc.exitCode === null && backendProc.signalCode === null;
  function closeServer() {
    server?.close();
    server?.closeAllConnections();
  }
  function shutdown() {
    if (stopping) return;
    stopping = true;
    closeServer();
    if (alive()) {
      backendProc.kill('SIGTERM');
      setTimeout(() => { if (alive()) backendProc.kill('SIGKILL'); }, 1500).unref();
    }
  }
  process.once('SIGINT', shutdown);
  process.once('SIGTERM', shutdown);
  process.once('exit', () => {
    closeServer();
    if (alive()) backendProc.kill('SIGKILL');
  });
  const fail = reason => {
    if (stopping) return;
    console.error('%s', reason);
    process.exitCode = 1;
    shutdown();
  };
  backendProc.on('error', err => fail(`Python process error: ${err.message}`));
  backendProc.once('exit', (code, signal) => fail(`Backend exited (${signal ?? code})`));
  try {
    const deadline = performance.now() + 15000;
    let ready = false;
    while (!stopping && performance.now() < deadline) {
      if (await checkHealthz(backendPort, Math.min(1500, deadline - performance.now()))) {
        ready = true;
        break;
      }
      await new Promise(resolve => setTimeout(resolve, Math.min(100, Math.max(0, deadline - performance.now()))));
    }
    if (stopping) return;
    if (!ready) throw new Error('Backend did not become ready within 15 seconds');
    server = createProxy(backendPort, backendToken, (process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '').trim(), preload);
    await listen(server, publicPort);
    console.log(`[coding-hub-sidecar] listening on ${loopback}:${server.address().port}`);
    server.on('error', err => fail(`Proxy error: ${err.message}`));
  } catch (err) { fail(err.message); }
}

if (process.argv[1] && isFile(process.argv[1]) && fs.realpathSync(process.argv[1]) === fs.realpathSync(filename)) {
  main().catch(err => { console.error('%s', err.message); process.exitCode = 1; });
}
