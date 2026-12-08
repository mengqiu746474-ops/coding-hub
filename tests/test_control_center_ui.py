"""Exercise actual console scripts with a small DOM stand-in, without a browser."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ControlCenterUITest(unittest.TestCase):
    def test_route_badges_and_component_action_wiring(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
class Element {
  constructor(tagName) {
    this.tagName = tagName; this.attributes = new Set();
    this.dataset = {}; this.children = []; this.value = ''; this.listeners = {};
    this.classList = { toggle() {} }; this._text = '';
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent ?? child).join(''); }
  get childElementCount() { return this.children.length; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this._text = ''; this.children = items; }
  querySelector(tagName) { return this.children.find(child => child.tagName === tagName); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  setAttribute() {} focus() {}
  toggleAttribute(name, enabled) { enabled ? this.attributes.add(name) : this.attributes.delete(name); }
}
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
};
const metrics = Object.fromEntries(['activeProjects', 'activeTurns', 'active', 'native', 'api', 'muse', 'waiting', 'unknown']
  .map(key => {
    const field = new Element('dd'); field.dataset.count = key; return [key, field];
  }));
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: selector => selector === '[data-count]' ? Object.values(metrics) : [],
    createElement: tagName => new Element(tagName), addEventListener() {}, hidden: false },
  location: { hash: '' }, addEventListener() {}, URL,
  AbortSignal: { timeout() {} }, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}),
});
context.window = context;
for (const name of ['component-update.js', 'app.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], name), 'utf8'), context);
}
const run = code => vm.runInContext(code, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
const fixture = {
  id: 'fixture', name: 'Fixture', currentCommit: '1'.repeat(40), latestCommit: '2'.repeat(40),
  updateAvailable: true, updatePolicy: 'manual', licenseChanged: true,
  licenseImpact: { changed: true,
    current: { license: 'MIT', noticeFile: 'NOTICE', noticeSha256: 'old-notice' },
    latest: { license: 'MIT', noticeFile: 'NOTICE', noticeSha256: 'new-notice' } },
};
context.fixture = fixture;
element('component-token').value = 'test-only-token';
const requests = [];
const response = (ok, payload) => ({ ok, status: ok ? 200 : 500, json: async () => payload });
function clickUpdate() {
  const button = new Element(); button.dataset.componentId = 'fixture';
  button.dataset.componentAction = 'update';
  element('upstream-components').listeners.click({ target: { closest: () => button } });
  return button;
}
(async () => {
  for (const label of ['自动', '指定', '指定·降级']) {
    context.selection = label;
    assert.equal(run('routeBadge(selection).textContent'), label);
  }
  assert.match(run('licenseImpactContent(fixture.licenseImpact).textContent'), /old-notice.*new-notice/);
  run('state.upstreamComponents = [normalizedComponent(fixture)]');
  let confirmation;
  context.confirm = text => { confirmation = text; return false; };
  context.fetch = async (url, options = {}) => {
    requests.push({ url, options });
    return response(true, options.method === 'POST' ? { component: fixture } : { components: [fixture] });
  };
  const rejectedButton = clickUpdate();
  assert.equal(rejectedButton.disabled, true);
  await flush();
  assert.equal(requests.length, 0);
  assert.match(confirmation, /old-notice.*\n.*new-notice/);
  assert.equal(run('state.componentBusy'), '');
  assert.match(element('component-feedback').textContent, /已取消更新/);
  context.confirm = () => true;
  clickUpdate();
  await flush();
  const posts = requests.filter(request => request.options.method === 'POST');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/api/components/update');
  assert.equal(JSON.parse(posts[0].options.body).allowLicenseChange, true);
  assert.equal(run('state.componentBusy'), '');
  run('state.upstreamComponents = [normalizedComponent(fixture)]');
  const select = new Element(); select.dataset.componentPolicy = 'fixture'; select.value = 'auto';
  context.fetch = async () => response(false, { error: 'disk failure' });
  element('upstream-components').listeners.change({ target: { closest: () => select } });
  assert.equal(select.disabled, true);
  await flush();
  assert.equal(select.value, 'manual');
  assert.equal(run('state.upstreamComponents[0].policy'), 'manual');
  assert.equal(run('state.componentBusy'), '');
  assert.match(element('component-feedback').textContent, /disk failure/);

  context.treeFixture = { projects: [], agents: [], projectTree: [{
    name: '电脑和NAS调试', path: 'C:/projects/tools', chats: [{
      sessionId: 'chat-1', title: '查找 ponytail 项目', model: 'main-model', status: 'unobserved',
      actualModel: 'served-main', requestedModel: 'requested-main', totalAgents: 25, agentsTruncated: true,
      agents: [{ agentId: 'child-1', agentName: '实现成员', model: 'worker-model',
        role: 'coding_implementer', status: 'unobserved', selectionLabel: '指定' }],
    }],
  }] };
  run('renderProjectTree(treeFixture)');
  assert.match(element('project-agents').textContent, /电脑和NAS调试/);
  assert.match(element('project-agents').textContent, /查找 ponytail 项目/);
  assert.match(element('project-agents').textContent, /实现成员.*worker-model/);
  assert.match(element('project-agents').textContent, /共 25 个子代理 · 当前展示 1 个/);
  assert.match(element('project-agents').textContent, /仅展示最近记录/);
  assert.doesNotMatch(element('project-agents').textContent, /1 个运行中/);
  const fullInactiveProject = element('project-agents').children[1].children[1].children[0];
  const overviewInactiveProject = element('overview-projects').children[1].children[1].children[0];
  fullInactiveProject.open = false;
  overviewInactiveProject.open = true;
  run('renderProjectTree(treeFixture)');
  assert.equal(element('project-agents').children[1].children[1].children[0].open, false);
  assert.equal(element('overview-projects').children[1].children[1].children[0].open, true);
  for (const query of ['served-main', 'requested-main']) {
    context.query = query;
    run('renderProjectTree(treeFixture, { query })');
    assert.equal(element('project-agents').hidden, false);
    assert.equal(element('project-agents').children[1].children[1].children[0].open, false);
  }
  run("renderProjectTree(treeFixture, {query: 'worker-model', source: 'native'})");
  assert.equal(element('project-agents').hidden, false);
  run("renderProjectTree(treeFixture, {query: 'missing-model'})");
  assert.equal(element('project-agents').hidden, true);
  assert.equal(element('project-agents-empty').hidden, false);

  const heartbeat = '2026-01-02T03:04:05Z';
  const expired = '2026-01-03T03:04:05Z';
  const chat = context.treeFixture.projectTree[0].chats[0];
  Object.assign(chat, { harness: 'Codex Desktop', heartbeatAt: heartbeat, status: 'unknown' });
  Object.assign(chat.agents[0], { harness: 'Hermes', heartbeatAt: heartbeat, expiresAt: expired, status: 'unknown' });
  run("renderProjectTree(treeFixture, {query: 'hermes'})");
  const unknownTree = element('project-agents').textContent;
  assert.match(unknownTree, /主模型 · served-main · 软件 Codex Desktop/);
  assert.match(unknownTree, /最近心跳 .*无法确认当前运行状态/);
  assert.match(unknownTree, /最近心跳 .*活动记录过期于 .*软件 Hermes/);
  assert.match(run('agentRow(treeFixture.projectTree[0].chats[0].agents[0]).textContent'), /活动记录过期于/);

  delete chat.actualModel;
  Object.assign(chat, { source: 'host', modelSource: 'persistent-metadata', harness: 'codex-desktop', harnessName: 'Codex', status: 'idle' });
  Object.assign(chat.agents[0], { source: 'host', modelSource: 'persistent-metadata', harness: 'workbuddy', harnessName: 'WorkBuddy', status: 'notLoaded' });
  run("renderProjectTree(treeFixture, {query: 'workbuddy', source: 'host'})");
  const configuredTree = element('project-agents').textContent;
  assert.match(configuredTree, /配置记录 · main-model · 软件 Codex.*已空闲.*配置记录 · worker-model.*软件 WorkBuddy.*未加载/);
  assert.doesNotMatch(configuredTree, /实际/);
  assert.match(run('agentRow(treeFixture.projectTree[0].chats[0].agents[0]).textContent'), /其他 Agent.*配置记录 · worker-model/);
  chat.agents[0].modelSource = 'runtime-event';
  run('renderProjectTree(treeFixture)');
  assert.match(element('project-agents').textContent, /实际模型 · worker-model/);

  const liveKeys = ['activeProjects', 'activeTurns', 'active', 'native'];
  const counts = Object.fromEntries(Object.keys(metrics).map(key => [key, 0]));
  const snapshot = { counts, agents: [], projects: [{ path: 'C:/projects/tools', activeTurns: 0, activeAgents: 0 }] };
  const render = (fields = {}) => {
    context.metricsFixture = { ...snapshot, ...fields };
    run('state.snapshot = metricsFixture; renderSnapshot(metricsFixture)');
  };
  render({ nativeSync: { status: 'unavailable', reason: '等待宿主事件' } });
  for (const key of liveKeys) {
    assert.equal(metrics[key].textContent, '—');
    assert.equal(metrics[key].attributes.has('data-missing'), true);
  }
  for (const key of ['api', 'muse', 'waiting', 'unknown']) assert.equal(metrics[key].textContent, '0');
  assert.match(element('native-sync-notice').textContent, /实时采集未连接，不能判断为 0.*等待宿主事件/);
  assert.match(element('project-list').textContent, /顶层任务 — · 活跃子代理 —/);
  const hook = { native: { source: 'codex-hooks', currentSession: true, lastSeenAt: heartbeat } };
  render({ nativeSync: { status: 'stale', observedAt: heartbeat }, components: hook,
    counts: { ...counts, activeProjects: 1, activeTurns: 2, active: 1000, native: 3, api: 4 } });
  assert.deepEqual(liveKeys.map(key => metrics[key].textContent), ['≥1', '≥2', '≥1,000', '≥3']);
  assert.equal(metrics.api.textContent, '4');
  assert.equal(metrics.active.attributes.has('data-missing'), false);
  assert.match(element('native-sync-notice').textContent, /实时采集已过期.*≥ 表示已采集的下限.*最近采集/);
  render({ nativeSync: { status: 'connected', source: 'codex-hooks', observedAt: heartbeat } });
  for (const key of liveKeys) assert.equal(metrics[key].textContent, '0');
  assert.match(element('native-sync-notice').textContent, /实时采集已连接.*Codex Hooks/);
  render({ nativeSync: { status: 'connected', complete: false, scope: 'recent', omittedAgents: 7 },
    counts: { ...counts, activeProjects: 1, active: 2, api: 4 },
    projects: [{ path: 'C:/projects/tools', activeTurns: 0, activeAgents: 2 }] });
  assert.deepEqual(liveKeys.map(key => metrics[key].textContent), ['≥1', '—', '≥2', '—']);
  assert.equal(metrics.api.textContent, '4');
  assert.match(element('project-list').textContent, /顶层任务 — · 活跃子代理 ≥2/);
  assert.match(element('native-sync-notice').textContent, /实时状态已连接.*下限.*近期聊天.*省略 7 个子代理/);
  assert.doesNotMatch(element('native-sync-notice').textContent, /未连接/);
  render({ nativeSync: { status: 'connected', complete: true } });
  for (const key of liveKeys) assert.equal(metrics[key].textContent, '0');
  context.sourceFixture = [
    { harnessName: 'Codex', status: 'connected' },
    { harnessName: 'WorkBuddy', status: 'unavailable', availability: 'not-running', reason: 'WorkBuddy 未运行' },
    { harnessName: 'Claude Code', status: 'unavailable', availability: 'not-installed' },
  ];
  run('renderHostSources(sourceFixture)');
  assert.match(element('host-sources').textContent, /Codex已连接.*WorkBuddy未运行.*Claude Code未安装/);
  render({ components: hook });
  assert.equal(metrics.native.textContent, '0');
  render({ components: { native: { source: 'codex-hooks', currentSession: true } }, coverage: { native: true } });
  assert.equal(metrics.native.textContent, '—');
  assert.match(element('native-sync-notice').textContent, /实时采集未连接/);

  element('component-token').value = '';
  run("state.managementToken = ''");
  let bootstrapCalls = 0;
  context.fetch = async url => {
    assert.equal(url, '/api/bootstrap'); bootstrapCalls += 1;
    return response(true, { token: 'memory-only-test-token' });
  };
  const access = await Promise.all([run('managementAccess()'), run('managementAccess()')]);
  assert.equal(access[0], 'memory-only-test-token');
  assert.equal(access[1], 'memory-only-test-token');
  assert.equal(bootstrapCalls, 1);
  assert.equal(element('component-token').value, '');
  context.fetch = async () => ({ ok: false, status: 403, json: async () => ({ error: 'forbidden' }) });
  await assert.rejects(run("componentRequest('/api/components/check', {id: 'fixture'})"), /管理令牌/);
  assert.equal(run('state.managementToken'), '');
  assert.equal(bootstrapCalls, 1); // Never replay a refused mutation automatically.
  context.fetch = async url => {
    assert.equal(url, '/api/bootstrap'); bootstrapCalls += 1;
    return response(true, { token: 'replacement-token' });
  };
  assert.equal(await run('managementAccess()'), 'replacement-token');
  assert.equal(bootstrapCalls, 2);
  element('component-token').value = 'manual-token';
  context.fetch = async () => ({ ok: false, status: 403, json: async () => ({ error: 'forbidden' }) });
  await assert.rejects(run("componentRequest('/api/components/check', {id: 'fixture'})"), /管理令牌/);
  assert.equal(element('component-token').value, 'manual-token');

  const oldOrigin = 'http://127.0.0.1:8766';
  const newOrigin = 'http://127.0.0.1:8767';
  const navigations = [];
  context.location = { origin: oldOrigin, hash: '#projects', replace: url => navigations.push(url) };
  const pointer = { schemaVersion: 1, url: newOrigin + '/', startedAt: heartbeat, protocolVersion: 3 };
  for (const url of [oldOrigin + '/', 'https://127.0.0.1:8767/', 'http://127.0.0.1/',
    'http://127.0.0.1:0/', 'http://127.0.0.1:65536/', 'http://localhost:8767/', 'http://127.1:8767/',
    'http://name:pass@127.0.0.1:8767/', newOrigin + '/?token=x', newOrigin + '/#agents',
    newOrigin + '/healthz', newOrigin + '/\n', 'http://example.com:8767/']) {
    context.pointer = { ...pointer, url };
    assert.equal(run('runtimeTarget(pointer, location.origin)'), null, url);
  }
  context.pointer = { ...pointer, protocolVersion: 2 };
  assert.equal(run('runtimeTarget(pointer, location.origin)'), null);

  const runtimeRequests = [];
  context.AbortSignal.timeout = ms => ({ ms });
  context.fetch = async (url, options) => {
    runtimeRequests.push(url);
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.equal(options.signal.ms, 2000);
    assert.equal(options.headers, undefined);
    if (url === '/assets/runtime-location.json') return response(true, pointer);
    assert.equal(url, newOrigin + '/healthz');
    assert.equal(options.mode, 'no-cors');
    assert.equal(options.referrerPolicy, 'no-referrer');
    return { type: 'opaque', json() { throw new Error('Opaque body must stay unread'); } };
  };
  run("state.ready = false; state.poll = null; state.reviewBusy = ''; state.museBrowserBusy = ''");
  await run('start()');
  assert.deepEqual(runtimeRequests, ['/assets/runtime-location.json', newOrigin + '/healthz']);
  assert.deepEqual(navigations, [newOrigin + '/#projects']);
  assert.equal(run('state.ready'), false);
  context.document.referrer = newOrigin + '/';
  assert.equal(await run('resolveRuntime()'), false);
  assert.equal(runtimeRequests.length, 3); // Do not probe a target that just redirected back here.
  context.document.referrer = '';
  context.fetch = async url => {
    if (url === '/assets/runtime-location.json') return response(true, pointer);
    throw new Error('Target unavailable');
  };
  assert.equal(await run('resolveRuntime()'), false);
  assert.equal(navigations.length, 1);

  let finishPointerRequest;
  const queuedPointer = new Promise(resolve => { finishPointerRequest = resolve; });
  const startupRequests = [];
  context.fetch = async url => {
    startupRequests.push(url);
    if (url === '/assets/runtime-location.json') return queuedPointer;
    if (url === '/api/snapshot') return response(true, snapshot);
    if (url === '/api/components') return response(true, { components: [] });
    if (url === '/api/review-settings') return response(true, {
      settings: { mode: 'auto', model: null },
      models: [], catalog: { source: 'local' }, fallback: { enabled: true },
    });
    if (url === '/api/agent-paths') return response(true, {
      store: { schemaVersion: 1, defaultInstallRoot: 'D:\\工具', preferInstallDirForData: true, agents: [] },
      resolved: [],
    });
    if (url === '/api/muse-browser') return response(true, {
      settings: { port: 9222, browser: 'default' },
      status: { state: 'ready', browserRunning: true, loggedIn: true, composerReady: true, message: '已连接' },
      bridge: { configuredPort: 9222, routedPort: 9222, portApplied: true },
    });
    throw new Error(`Unexpected startup request ${url}`);
  };
  const startup = run('start()');
  element('refresh').listeners.click();
  element('reload-upstream-components').listeners.click();
  assert.deepEqual(startupRequests, ['/assets/runtime-location.json']);
  finishPointerRequest(response(false, {}));
  await startup;
  await flush();
  assert.deepEqual(startupRequests, [
    '/assets/runtime-location.json', '/api/snapshot', '/api/components',
    '/api/review-settings', '/api/agent-paths', '/api/muse-browser',
  ]);
  assert.equal(run('state.ready'), true);
  assert.equal(navigations.length, 1);

  const html = fs.readFileSync(path.join(process.argv[1], 'index.html'), 'utf8');
  assert.match(html, /任务路由/);
  assert.match(html, /id="overview-quota"/);
  assert.match(html, /id="custom-provider-test"/);
  assert.match(html, /id="custom-provider-fetch"/);
  run('updateView()');
  assert.match(context.document.title || '', /任务路由/);

  context.richSnap = {
    counts: { activeProjects: 1, activeTurns: 1, active: 1, native: 0, api: 1, muse: 0, waiting: 0, unknown: 0 },
    projects: [], coverage: {}, components: {},
    quotaSummary: {
      hostNative: {
        available: true, overallTone: 'warning', minPct: 14,
        groups: { gemini: { group: 'gemini', label: 'Gemini 4', displayTone: 'warning', weeklyTight: true, fiveHour: { pct: 55, tone: 'ok' }, weekly: { pct: 14, tone: 'warning' } } },
      },
      localGateway: { configured: true, available: true, tone: 'warning', accountsReady: 2, rateLimited10m: 1, expiringPriority: 0 },
      customPool: { enabledProviders: 1, enabledModels: 3, blockedProviders: 0, degradedProviders: 0, tone: 'ok' },
    },
    agents: [{
      agentId: 'w-stall', source: 'api', model: 'gpt-6.1-sol', status: 'working',
      phase: 'streaming', step: 3, maxSteps: 9, elapsedSeconds: 125, silentSeconds: 95, stallSuspected: true,
      recentActivity: [{ label: 'run_command', status: 'completed', durationMs: 420 }],
    }],
    projectTree: [{
      name: '任务路由', path: 'C:/repo', chats: [{
        sessionId: 'chat-rich', title: '流式调试', status: 'working',
        phase: 'streaming', elapsedSeconds: 125, silentSeconds: 95, stallSuspected: true,
        agents: [{
          agentId: 'w-stall', agentName: '长思考成员', role: 'implementer', status: 'working',
          phase: 'tool', phaseDetail: 'read_file', step: 3, maxSteps: 9, elapsedSeconds: 45,
          recentActivity: [{ label: 'read_file', status: 'running' }],
        }],
      }],
    }],
  };
  element('agent-search').value = '';
  run("state.source = ''; state.snapshot = richSnap; renderSnapshot(richSnap)");
  assert.match(element('overview-quota').textContent, /Gemini 4.*周限吃紧.*5h55%.*周14%/);
  assert.match(element('overview-quota').textContent, /就绪账号 2 · 10m 限流 1/);
  assert.match(element('overview-quota').textContent, /1 渠道 \/ 3 模型/);
  assert.match(element('project-agents').textContent, /疑似静默断流.*仅预警/);
  assert.match(element('project-agents').textContent, /执行工具：read_file · 步骤 3\/9 · 用时 45s/);

  // Theme preference and host theme-change luminance sync + explicit fresh refresh
  const docEl = { dataset: {} };
  context.document.documentElement = docEl;
  const freshUrls = [];
  context.fetch = async (url) => {
    freshUrls.push(url);
    return response(true, context.richSnap);
  };
  run("applyThemePreference('dark')");
  assert.equal(docEl.dataset.theme, 'dark');
  assert.match(element('theme-toggle').textContent, /深色/);
  run("applyThemePreference('system')");
  context.hostMsg = { data: { type: 'theme-change', payload: { cssVariables: { '--background': '#1b1b1b' } } } };
  run("state.hostDarkHint = parseCssColorLuminance(hostMsg.data.payload.cssVariables['--background']) < 0.45; applyThemePreference(state.themePreference)");
  assert.equal(docEl.dataset.theme, 'dark');
  assert.match(element('theme-toggle').textContent, /跟随宿主\(深\)/);
  await run("refresh({ fresh: true })");
  assert.equal(freshUrls[0], '/api/snapshot?fresh=1');

  // Overview recent-agents surfaces active top-level turns & model details alongside subagents
  context.topTurnSnap = {
    counts: { activeProjects: 1, activeTurns: 1, active: 0, native: 0, api: 0, muse: 0, waiting: 0, unknown: 0 },
    projects: [], coverage: {}, components: {},
    agents: [{ agentId: 'old-dead', source: 'api', model: 'legacy-m', status: 'unknown', heartbeatAt: '2026-12-02T00:00:00Z' }],
    activeTurnDetails: [{ sessionId: 'main-8400', title: '游先锋压缩工作台', routeSource: 'antigravity-host', harness: 'antigravity', model: 'gemini-4-hydrogen-high', status: 'working', phase: 'thinking' }],
    projectTree: [{
      name: '编程综合体', path: 'C:/repo', chats: [{
        sessionId: 'main-8400', title: '游先锋压缩工作台', status: 'working', model: 'gemini-4-hydrogen-high', agents: [],
      }],
    }],
  };
  run("state.snapshot = topTurnSnap; renderSnapshot(topTurnSnap)");
  assert.match(element('recent-agents').children[0].textContent, /游先锋压缩工作台.*顶层主对话.*gemini-4-hydrogen-high/);
  assert.match(element('overview-projects').textContent, /模型 gemini-4-hydrogen-high/);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(
            ['node', '-e', script, str(ROOT / 'control-center')],
            capture_output=True, text=True, encoding='utf-8', timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == '__main__':
    unittest.main()
