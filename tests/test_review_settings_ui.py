"""DOM VM tests for review settings, activity grouping, and Muse browser controls."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ReviewSettingsUITest(unittest.TestCase):
    def test_review_muse_and_activity_interactions(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tagName) {
    this.tagName = tagName; this.attributes = new Set(); this.dataset = {};
    this.children = []; this.value = ''; this.checked = false; this.disabled = false;
    this.hidden = false; this.listeners = {}; this.classList = { toggle() {} }; this._text = '';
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
  document: {
    getElementById: element,
    querySelectorAll: selector => selector === '[data-count]' ? Object.values(metrics) : [],
    createElement: tagName => new Element(tagName),
    addEventListener() {}, hidden: false,
  },
  location: { hash: '', origin: '' }, addEventListener() {}, URL,
  AbortSignal: { timeout() {} }, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}),
});
context.window = context;
for (const name of ['component-update.js', 'app.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], name), 'utf8'), context);
}
vm.runInContext("state.reviewBusy = ''; state.museBrowserBusy = ''", context);
const run = code => vm.runInContext(code, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
const response = (ok, payload) => ({ ok, status: ok ? 200 : 500, json: async () => payload });

(async () => {
const html = fs.readFileSync(path.join(process.argv[1], 'index.html'), 'utf8');
assert.match(html, /href="#review-settings"/);
assert.match(html, /for="review-model"/);
assert.match(html, /href="#muse-browser"/);
assert.match(html, /for="muse-browser-port"/);
assert.match(html, /id="muse-browser-wake"/);

const reviewPayload = {
  settings: { mode: 'manual', model: 'glm-4.7' },
  models: [
    { id: 'glm-4.7', eligible: true, reason: '目录标记可用于最终审查。' },
    { id: 'old-model', eligible: false, reason: '接口返回该模型近期失联。' },
  ],
  catalog: { source: 'live', updatedAt: '2026-12-03T08:00:00Z' },
  fallback: { enabled: true },
};
context.reviewPayload = reviewPayload;
run("renderReviewSettings(reviewPayload, { statusMessage: '已读取' })");
assert.equal(element('review-mode-manual').checked, true);
assert.equal(element('review-model').value, 'glm-4.7');
assert.equal(element('review-custom-model').value, '');
assert.match(element('review-model-list').textContent, /glm-4\.7.*可作最终审查/);
assert.match(element('review-model-list').textContent, /old-model.*不适合最终审查.*接口返回该模型近期失联/);
assert.match(element('review-fallback-status').textContent, /失联自动选择已开启/);
assert.match(element('review-catalog-status').textContent, /实时目录.*更新于/);

const requests = [];
element('component-token').value = 'ui-test-token';
context.fetch = async (url, options = {}) => {
  requests.push({ url, options });
  return response(true, {
    settings: { mode: 'manual', model: 'unlisted-safe-model' },
    models: reviewPayload.models,
    catalog: { source: 'live' }, fallback: { enabled: true },
  });
};
element('review-custom-model').value = 'unlisted-safe-model';
run('state.reviewDirty = true');
element('review-settings-form').listeners.submit({ preventDefault() {} });
await flush();
const saveRequest = requests.find(request => request.url === '/api/review-settings');
assert.equal(saveRequest.options.headers['X-Coding-Hub-Token'], 'ui-test-token');
assert.deepEqual(JSON.parse(saveRequest.options.body), { mode: 'manual', model: 'unlisted-safe-model' });
assert.equal(element('review-custom-model').value, 'unlisted-safe-model');
assert.match(element('review-settings-status').textContent, /已保存.*对新创建的团队生效/);

const requestCountBeforeRefresh = requests.length;
element('review-custom-model').value = 'edited-safe-model';
run('state.reviewDirty = true');
context.fetch = async (url, options = {}) => {
  requests.push({ url, options });
  return response(true, {
    settings: { mode: 'manual', model: 'saved-safe-model' },
    models: [{ id: 'cached-model', eligible: true }],
    catalog: { source: 'cached', error: '上游目录暂时不可用' }, fallback: { enabled: true },
  });
};
element('review-models-refresh').listeners.click();
await flush();
const refreshRequest = requests.find(request => request.url === '/api/review-models/refresh');
assert.ok(refreshRequest);
assert.equal(refreshRequest.options.body, undefined);
assert.equal(requests.length, requestCountBeforeRefresh + 1);
assert.match(element('review-settings-status').textContent, /刷新失败.*上游目录暂时不可用.*已保留当前目录/);
assert.match(element('review-model-list').textContent, /cached-model/);
assert.equal(element('review-custom-model').value, 'edited-safe-model');

const snapshot = {
  counts: Object.fromEntries(Object.keys(metrics).map(key => [key, 0])),
  agents: [], projects: [], projectTree: [], generatedAt: '2026-12-03T08:01:00Z',
};
context.fetch = async url => {
  assert.equal(url, '/api/snapshot');
  return response(true, snapshot);
};
await run('getSnapshot()');
assert.equal(element('review-custom-model').value, 'edited-safe-model');
assert.equal(element('review-mode-manual').checked, true);

context.teamComponent = {
  capability: 'available', runtimeStatus: 'running', activeAgents: 2, activeRuns: 1,
  source: 'team-runner', status: 'connected',
};
assert.match(run("componentRow('team', teamComponent).textContent"), /组件可用.*正在运行.*运行任务 2.*正在运行 · 1 个流程/);
assert.doesNotMatch(run("componentRow('team', {capability:'available',runtimeStatus:'idle',activeAgents:0,activeRuns:0}).textContent"), /正在运行/);
context.oldComponent = { capability: 'available', status: 'connected' };
assert.match(run("componentRow('team', oldComponent).textContent"), /组件可用.*已接入采集/);

const musePayload = {
  settings: { port: 9223, browser: 'edge' },
  status: { state: 'unknown', browserRunning: null, loggedIn: null, composerReady: null, message: '三段状态尚未确认' },
  bridge: { configuredPort: 9222, routedPort: 9223, portApplied: false },
};
context.musePayload = musePayload;
run("renderMuseBrowser(musePayload, { statusMessage: '已读取' })");
assert.equal(element('muse-browser-port').value, '9223');
assert.equal(element('muse-browser-choice').value, 'edge');
assert.equal(element('muse-browser-cdp').textContent, '状态未知');
assert.equal(element('muse-login').textContent, '状态未知');
assert.equal(element('muse-composer').textContent, '状态未知');
assert.match(element('muse-bridge-status').textContent, /现有桌面 MCP 配置端口 9222/);
assert.match(element('muse-bridge-status').textContent, /Hub 独立路由端口 9223/);
assert.match(element('muse-bridge-status').textContent, /需重载后才更新/);
assert.match(element('muse-bridge-status').textContent, /当前桌面连接沿用启动时的配置/);
assert.doesNotMatch(element('muse-bridge-status').textContent, /可以热重载|会热重载/);

let museRequests = 0;
context.fetch = async (url, options = {}) => {
  museRequests += 1;
  return response(true, musePayload);
};
element('muse-browser-port').value = '1023';
element('muse-browser-form').listeners.submit({ preventDefault() {} });
assert.equal(museRequests, 0);
assert.match(element('muse-browser-feedback').textContent, /1024–65535/);
element('muse-browser-port').value = '9223';
element('muse-browser-form').listeners.submit({ preventDefault() {} });
await flush();
assert.equal(museRequests, 1);
const museSave = context.fetch;
let wakeBody;
context.fetch = async (url, options = {}) => {
  assert.equal(url, '/api/muse-browser/wake');
  wakeBody = options.body;
  return response(true, musePayload);
};
element('muse-browser-wake').listeners.click();
await flush();
assert.equal(wakeBody, undefined);
assert.equal(museRequests, 1);
context.fetch = async () => response(false, { error: 'muse status unavailable' });
await run('loadMuseBrowser()');
assert.match(element('muse-browser-message').textContent, /muse status unavailable/);
assert.equal(element('muse-browser-feedback').dataset.tone, 'negative');

context.mixedFixture = {
  projects: [], agents: [],
  projectTree: [{
    id: 'mixed', name: '混合项目', path: 'C:/projects/mixed', chats: [
      { sessionId: 'main-active', title: '主聊天活跃', status: 'active', agents: [{ agentId: 'a1', status: 'idle' }] },
      { sessionId: 'child-active', title: '子代理活跃', status: 'idle', agents: [{ agentId: 'a2', status: 'working' }] },
      { sessionId: 'waiting-chat', title: '等待聊天', status: 'waiting', agents: [] },
      { sessionId: 'unknown-chat', title: '状态未知聊天', status: 'unknown', agents: [] },
    ],
  }],
};
run('renderProjectTree(mixedFixture)');
const fullActive = element('project-agents').children[0];
const fullInactive = element('project-agents').children[1];
assert.match(fullActive.textContent, /活跃任务/);
assert.match(fullInactive.textContent, /不活跃任务/);
assert.match(fullActive.textContent, /主聊天活跃/);
assert.match(fullActive.textContent, /子代理活跃/);
assert.match(fullInactive.textContent, /等待聊天/);
assert.match(fullInactive.textContent, /状态未知聊天/);
assert.match(fullInactive.textContent, /等待中/);
assert.match(fullInactive.textContent, /状态未知/);
assert.equal(fullActive.open, true);
assert.equal(fullInactive.open, false);
assert.notEqual(fullActive.children[1].children[0].dataset.projectKey,
  fullInactive.children[1].children[0].dataset.projectKey);
assert.match(element('overview-projects').children[0].textContent, /主聊天活跃/);
assert.match(element('overview-projects').children[0].textContent, /子代理活跃/);

fullInactive.open = true;
fullInactive.children[1].children[0].open = true;
run('renderProjectTree(mixedFixture)');
assert.equal(element('project-agents').children[1].open, true);
assert.equal(element('project-agents').children[1].children[1].children[0].open, true);
const chats = context.mixedFixture.projectTree[0].chats;
chats.find(chat => chat.sessionId === 'main-active').status = 'completed';
chats.find(chat => chat.sessionId === 'waiting-chat').status = 'running';
run('renderProjectTree(mixedFixture)');
assert.match(element('project-agents').children[0].textContent, /等待聊天/);
assert.doesNotMatch(element('project-agents').children[0].textContent, /主聊天活跃/);
assert.match(element('project-agents').children[1].textContent, /主聊天活跃/);
assert.match(element('project-agents').children[1].textContent, /已完成/);
assert.equal(element('project-agents').children[1].open, true);

run("renderProjectTree(mixedFixture, { query: '状态未知' })");
assert.equal(element('project-agents').hidden, false);
assert.match(element('project-agents').children[1].textContent, /状态未知聊天/);

context.autoMuseReads = [];
context.location.hash = '#muse-browser';
run("state.museBrowserBusy = ''; state.museBrowserDirty = true; state.museBrowserLastCheck = 0");
run('loadMuseBrowser = async options => autoMuseReads.push(options)');
run('pollMuseBrowser()');
assert.equal(context.autoMuseReads.length, 1);
assert.equal(context.autoMuseReads[0].preserveForm, true);
assert.equal(context.autoMuseReads[0].quiet, true);
run('pollMuseBrowser()');
assert.equal(context.autoMuseReads.length, 1);
context.document.hidden = true;
run('state.museBrowserLastCheck = 0; pollMuseBrowser()');
assert.equal(context.autoMuseReads.length, 1);

const councilDoc = {
  settings: { mode: 'auto', model: null },
  models: [
    { id: 'prov_1::gpt-6.2-astra', eligible: true },
    { id: 'local-pro', eligible: true },
    { id: 'local-sol', eligible: true },
  ],
  catalog: { source: 'live' },
  fallback: { enabled: true },
  council: {
    settings: { enabled: false, selectionMode: 'auto', seatCount: 3, trigger: 'immediate', passRule: 'majority', seats: [] },
    preselected: [
      { id: 'prov_1::gpt-6.2-astra', pool: 'custom' },
      { id: 'local-pro', pool: 'local' },
      { id: 'local-sol', pool: 'local' },
    ],
    backups: [
      { id: 'local-extra', pool: 'local' },
      { id: 'prov_1::alpha-fallback', pool: 'custom' },
    ],
    effectiveSeats: ['prov_1::gpt-6.2-astra', 'local-pro', 'local-sol'],
    candidates: [
      { id: 'prov_1::alpha-fallback', pool: 'custom', eligible: true },
      { id: 'prov_1::gpt-6.2-astra', pool: 'custom', eligible: true },
      { id: 'local-extra', pool: 'local', eligible: true },
      { id: 'local-pro', pool: 'local', eligible: true },
      { id: 'local-sol', pool: 'local', eligible: true },
    ],
    pools: { hasCustomPool: true, customEligible: 2, localEligible: 3 },
    fallbackApplied: false,
  },
};
context.councilDoc = councilDoc;
run("renderReviewSettings(councilDoc, { statusMessage: 'ok' })");
assert.equal(element('review-council-enabled').checked, false);
assert.match(element('review-model').textContent, /自动模式下不可选.*切换到「手动」后选择/);
assert.match(element('review-model').textContent, /local-pro · 本地模型池/);
assert.match(element('review-model').textContent, /prov_1::gpt-6\.2-astra · 自定义 API 池/);
assert.match(element('review-model-list').textContent, /local-pro.*本地模型池.*可作最终审查/);
assert.match(element('review-council-seats-preview').textContent, /gpt-6\.2-astra.*自定义 API 池/);
element('review-council-enabled').checked = true;
element('review-council-enabled').listeners.change?.({ target: element('review-council-enabled') });
run("state.reviewDirty = true; state.reviewCouncilDirty = true; renderCouncilControls({ preserve: true })");
// Verify auto-5 preserves backend quality order (preselected + backups) rather than alphabetical candidates order.
element('review-council-selection-auto3').checked = false;
element('review-council-selection-auto5').checked = true;
run('renderCouncilControls({ preserve: true })');
const auto5Text = element('review-council-seats-preview').textContent;
assert.ok(auto5Text.indexOf('gpt-6.2-astra') < auto5Text.indexOf('alpha-fallback'));
element('review-council-selection-auto5').checked = false;
element('review-council-trigger-immediate').checked = false;
element('review-council-trigger-after').checked = true;
element('review-council-rule-majority').checked = false;
element('review-council-rule-unanimous').checked = true;
element('review-council-fill-auto').listeners.click();
assert.equal(element('review-council-selection-manual').checked, true);
const savedBodies = [];
context.fetch = async (url, options = {}) => {
  savedBodies.push({ url, body: options.body ? JSON.parse(options.body) : null });
  return response(true, {
    ...councilDoc,
    settings: { mode: 'auto', model: null, council: savedBodies[savedBodies.length - 1].body.council },
  });
};
element('review-settings-form').listeners.submit({ preventDefault() {} });
await flush();
const submitted = savedBodies.find(item => item.url === '/api/review-settings');
assert.ok(submitted);
assert.equal(submitted.body.council.enabled, true);
assert.equal(submitted.body.council.selectionMode, 'manual');
assert.equal(submitted.body.council.trigger, 'after_rework');
assert.equal(submitted.body.council.passRule, 'unanimous');
assert.deepEqual(submitted.body.council.seats, ['prov_1::gpt-6.2-astra', 'local-pro', 'local-sol', 'local-extra', 'prov_1::alpha-fallback']);
// Verify missing/stale manual seats are still listed so users can uncheck them.
run("renderReviewSettings({ ...councilDoc, settings: { mode: 'auto', model: null, council: { ...councilDoc.council.settings, enabled: true, selectionMode: 'manual', seats: ['retired-seat'] } } }, { statusMessage: 'ok' })");
assert.match(element('review-council-seat-list').textContent, /retired-seat.*取消勾选可移除/);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''.strip()
        result = subprocess.run(
            ['node', '-e', script, str(ROOT / 'control-center')],
            capture_output=True, text=True, encoding='utf-8', timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == '__main__':
    unittest.main()
