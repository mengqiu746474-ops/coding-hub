"use strict";

const viewDescriptions = {
  overview: ["运行总览", "查看本机已接入的模型任务与记录范围。"],
  agents: ["子代理", "按入口查找任务、项目、模型和最近心跳。"],
  projects: ["项目与组件", "登记本机项目并查看路由组件的记录状态。"],
  "review-settings": ["审查设置", "设置新团队的最终审查模式和失联 fallback。"],
  "custom-models": ["自定义模型", "管理自定义模型与映射，配置自定义模型与本地自有模型的路由拆分。"],
  "muse-browser": ["Muse 浏览器", "管理 CDP 浏览器端口与连接状态。"],
};

const sourceNames = {
  api: "API",
  team: "团队运行器",
  native: "Codex 原生",
  host: "其他 Agent",
  muse: "Muse",
  "team-runner": "团队运行器",
  "model-router": "模型路由",
  "capability-router": "能力路由",
  "codex-hooks": "Codex Hooks",
  "codex-host-bridge": "Codex 桌面宿主",
  "user-specified": "用户指定",
  automatic: "自动选择",
  fallback: "故障降级",
};

const componentNames = {
  team: "团队运行器",
  modelRouter: "模型路由",
  muse: "Muse 能力路由",
  native: "Codex 原生",
  api: "API",
};

const reviewCatalogNames = {
  live: "实时目录",
  custom: "自定义与宿主实时目录",
  "host-native": "宿主原生实时目录",
  cached: "缓存目录",
  local: "本地目录",
  unavailable: "目录不可用",
};

const statusNames = {
  active: ["活跃", "positive"],
  running: ["运行中", "positive"],
  working: ["运行中", "positive"],
  idle: ["已空闲", "neutral"],
  notLoaded: ["未加载", "neutral"],
  waiting: ["等待中", "warning"],
  unknown: ["状态未知", "neutral"],
  connected: ["已接入采集", "positive"],
  waiting_for_hooks: ["等待 Hooks 事件", "warning"],
  unavailable: ["不可用", "warning"],
  stale: ["采集已过期", "warning"],
  unobserved: ["尚未观测到", "neutral"],
  disconnected: ["未连接", "negative"],
  succeeded: ["已完成", "positive"],
  completed: ["已完成", "positive"],
  ended: ["已结束", "neutral"],
  interrupted: ["已中断", "warning"],
  cancelled: ["已取消", "warning"],
  failed: ["失败", "negative"],
  error: ["出错", "negative"],
};

const dash = "—";
const nativeDependentCounts = new Set(["activeProjects", "activeTurns", "active", "native"]);
const numberFormat = new Intl.NumberFormat("zh-CN");
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});

const el = id => document.getElementById(id);
const countFields = document.querySelectorAll("[data-count]");
const viewLinks = document.querySelectorAll("[data-view-link]");
const filterButtons = document.querySelectorAll("[data-source]");
const state = {
  ready: false,
  snapshot: null,
  lastGoodAt: null,
  renderedData: "",
  source: "",
  poll: null,
  timer: null,
  upstreamComponents: [],
  upstreamLoaded: false,
  componentBusy: "",
  managementToken: "",
  tokenRequest: null,
  projectOpen: new Map(),
  activityOpen: new Map(),
  reviewSettings: null,
  reviewModels: [],
  reviewCatalog: {},
  reviewFallback: { enabled: false },
  reviewCouncil: null,
  reviewCouncilManualSeats: [],
  reviewCouncilHasSaved: false,
  reviewCouncilDirty: false,
  reviewLoaded: false,
  reviewDirty: false,
  reviewBusy: "",
  museBrowser: null,
  museBrowserLoaded: false,
  museBrowserDirty: false,
  museBrowserBusy: "",
  museBrowserLastCheck: 0,
  customModelsDoc: null,
  customModelsLoaded: false,
  customModelsLoading: false,
  customModelsBusy: "",
  customFetchedModelMeta: {},
  agentPathsDoc: null,
  agentPathsLoaded: false,
  agentPathsBusy: "",
  themePreference: "system",
  hostDarkHint: null,
  lastFocusRefreshAt: 0,
  pendingFresh: false,
  customModelsLastLoadedAt: 0,
};

for (const field of countFields) field.toggleAttribute("data-missing", true);

function display(value) {
  return typeof value === "string" && value.trim() ? value : dash;
}

function label(names, value) {
  return Object.hasOwn(names, value) ? names[value] : display(value);
}

function dateLabel(value, format = dateFormat) {
  if (!value) return dash;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? dash : format.format(date);
}

function observedCount(count, complete) {
  if (!Number.isSafeInteger(count) || count < 0 || (!complete && count === 0)) return dash;
  return (complete ? "" : "≥") + numberFormat.format(count);
}

function nativeCollection(data) {
  if (Object.hasOwn(data, "nativeSync")) return data.nativeSync || {};
  const hook = data.components?.native;
  if (hook?.source === "codex-hooks" && hook.currentSession === true && dateLabel(hook.lastSeenAt) !== dash) {
    return { status: "connected", source: hook.source, observedAt: hook.lastSeenAt };
  }
  return {};
}

function renderNativeCollection(collection, complete) {
  const notice = el("native-sync-notice");
  const messages = {
    connected: "Codex 原生实时采集已连接。",
    stale: "Codex 原生实时采集已过期，不能判断为 0。≥ 表示已采集的下限。",
    unavailable: "Codex 原生实时采集未连接，不能判断为 0。≥ 表示已采集的下限。",
  };
  const status = Object.hasOwn(messages, collection.status) ? collection.status : "unavailable";
  const observed = dateLabel(collection.observedAt);
  const partial = status === "connected" && !complete;
  const details = [partial
    ? "Codex 原生实时状态已连接，当前显示采集范围内的下限。— 表示无法确认是否为 0。"
    : messages[status]];
  if (partial) {
    const scopes = { recent: "近期聊天", selected: "选定的聊天", "all-loaded": "已加载的聊天" };
    if (Object.hasOwn(scopes, collection.scope)) details.push("采集范围为" + scopes[collection.scope] + "。");
    if (Number.isSafeInteger(collection.omittedAgents) && collection.omittedAgents > 0) {
      details.push("本次省略 " + numberFormat.format(collection.omittedAgents) + " 个子代理。");
    }
  }
  if (typeof collection.source === "string" && collection.source.trim()) {
    details.push("来源 " + label(sourceNames, collection.source));
  }
  if (observed !== dash) details.push("最近采集 " + observed);
  if (typeof collection.reason === "string" && collection.reason.trim()) details.push(collection.reason);
  const message = details.join(" ");
  if (notice.textContent !== message) notice.textContent = message;
  notice.hidden = false;
}

function unknownActivityDetail(record, showHeartbeat = true) {
  if (record.status !== "unknown") return "";
  const heartbeat = dateLabel(record.heartbeatAt);
  const expires = dateLabel(record.expiresAt);
  const details = [];
  if (showHeartbeat && heartbeat !== dash) details.push("最近心跳 " + heartbeat);
  details.push(expires !== dash && Date.parse(record.expiresAt) <= Date.now()
    ? "活动记录过期于 " + expires
    : "无法确认当前运行状态");
  return details.join(" · ");
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function statusDot(status) {
  const [text, tone] = Object.hasOwn(statusNames, status)
    ? statusNames[status]
    : [display(status), "neutral"];
  const dot = node("span", text, "status-dot");
  dot.dataset.tone = tone;
  return dot;
}

function requestedViewFromLocation() {
  const hash = location.hash ? location.hash.slice(1) : "";
  if (hash && Object.hasOwn(viewDescriptions, hash)) return hash;
  const rawSearch = (typeof window !== "undefined" && typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === "string" && window.__ANTIGRAVITY_SIDECAR_SEARCH__) || location.search || "";
  if (!rawSearch) return "";
  const normalized = rawSearch.startsWith("?") ? rawSearch : `?${rawSearch}`;
  const viewParam = new URLSearchParams(normalized).get("view") || "";
  return Object.hasOwn(viewDescriptions, viewParam) ? viewParam : "";
}

function updateView() {
  const view = requestedViewFromLocation() || "overview";
  const [title, description] = viewDescriptions[view];
  el("view-title").textContent = title;
  el("view-description").textContent = description;
  document.title = title + " · 任务路由";
  for (const name of Object.keys(viewDescriptions)) el("view-" + name).hidden = name !== view;
  for (const link of viewLinks) {
    if (link.dataset.viewLink === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (view === "custom-models" && state.ready && !state.customModelsBusy && !state.customModelsLoading) {
    if (!state.customModelsLoaded || Date.now() - state.customModelsLastLoadedAt > 15000) {
      loadCustomModels();
    }
  }
  if (view === "projects" && state.ready && !state.agentPathsLoaded && !state.agentPathsBusy) {
    loadAgentPaths();
  }
}

function showCollection(containerId, emptyId, elements, message) {
  const container = el(containerId);
  container.replaceChildren(...elements);
  container.hidden = elements.length === 0;
  const empty = el(emptyId);
  empty.hidden = !container.hidden;
  empty.textContent = message;
}

function firstPresent(source, keys) {
  if (!source || typeof source !== "object") return undefined;
  for (const key of keys) {
    if (source[key] !== undefined && source[key] !== null && source[key] !== "") return source[key];
  }
  return undefined;
}

function normalizedComponent(component, index) {
  if (!component || typeof component !== "object") return null;
  const id = firstPresent(component, ["id", "key", "slug"]);
  if (typeof id !== "string" || !id) return null;
  const versions = firstPresent(component, ["versions", "history"]);
  const previousVersion = firstPresent(component, ["rollbackVersion", "rollback_version",
    "previousVersion", "previous_version"]);
  const explicitPolicy = firstPresent(component, ["policy", "updatePolicy", "update_policy"]);
  return {
    id,
    name: firstPresent(component, ["name", "label", "title"]) || id,
    purpose: firstPresent(component, ["purpose", "description", "summary"]) || "当前服务未返回功能介绍，请重新加载最新版控制台。",
    features: Array.isArray(component.features) ? component.features : [],
    hubUsage: firstPresent(component, ["hubUsage", "hub_usage"]),
    updateHighlights: Array.isArray(component.updateHighlights) ? component.updateHighlights : [],
    upstreamUrl: firstPresent(component, ["upstreamUrl", "upstream_url", "repositoryUrl",
      "repository_url", "repoUrl", "repo_url", "sourceUrl", "source_url", "url"]),
    currentVersion: firstPresent(component, ["currentVersion", "current_version", "version"]),
    currentCommit: firstPresent(component, ["currentCommit", "current_commit", "commit", "ref"]),
    latestVersion: firstPresent(component, ["latestVersion", "latest_version"]),
    latestCommit: firstPresent(component, ["latestCommit", "latest_commit"]),
    releaseUrl: firstPresent(component, ["releaseNotesUrl", "release_notes_url"]),
    trackRef: firstPresent(component, ["trackRef", "track_ref"]),
    license: firstPresent(component, ["license", "spdxLicense", "spdx_license"]),
    policy: ["manual", "auto", "ignored"].includes(explicitPolicy) ? explicitPolicy : "manual",
    lastCheckedAt: firstPresent(component, ["lastCheckedAt", "last_checked_at", "checkedAt"]),
    updatedAt: firstPresent(component, ["updatedAt", "updated_at", "lastUpdatedAt", "last_updated_at"]),
    updateAvailable: firstPresent(component, ["updateAvailable", "update_available"]),
    updateStatus: firstPresent(component, ["updateStatus", "update_status", "state"]),
    updateSummary: firstPresent(component, ["updateSummary", "update_summary", "statusSummary", "status_summary"]),
    releaseNotes: firstPresent(component, ["releaseNotes", "release_notes", "changelog"]),
    diffs: firstPresent(component, ["diff", "fileDiffs", "file_diffs", "diffs"]),
    adaptationImpact: firstPresent(component, ["adaptationImpact", "adaptation_impact", "impact", "notes"]),
    licenseChanged: component.licenseChanged === true || component.license_changed === true,
    licenseImpact: firstPresent(component, ["licenseImpact", "license_impact"]),
    ignoredVersions: firstPresent(component, ["ignoredVersions", "ignored_versions"]),
    ignoredCommit: firstPresent(component, ["ignoredCommit", "ignored_commit"]),
    canRollback: Boolean(firstPresent(component, ["canRollback", "can_rollback"]))
      || Boolean(previousVersion) || (Array.isArray(versions) && versions.length > 0),
    rollbackVersion: previousVersion,
    versions: Array.isArray(versions) ? versions : [],
    source: firstPresent(component, ["source"]),
    vendored: Boolean(firstPresent(component, ["vendored"])),
    registryAllowlisted: Boolean(firstPresent(component, ["registryAllowlisted", "registry_allowlisted"])),
    marketplaceVisible: Boolean(firstPresent(component, ["marketplaceVisible", "marketplace_visible"])),
    installed: Boolean(firstPresent(component, ["installed"])),
    installPath: firstPresent(component, ["installPath", "install_path"]),
    installedVersion: firstPresent(component, ["installedVersion", "installed_version"]),
    hasHooks: Boolean(firstPresent(component, ["hasHooks", "has_hooks"])),
    hookTrust: firstPresent(component, ["hookTrust", "hook_trust"]),
    hasMcp: Boolean(firstPresent(component, ["hasMcp", "has_mcp"])),
    mcpEnabled: firstPresent(component, ["mcpEnabled", "mcp_enabled"]),
    runtimeObserved: Boolean(firstPresent(component, ["runtimeObserved", "runtime_observed"])),
    actualRun: Boolean(firstPresent(component, ["actualRun", "actual_run"])),
  };
}

function componentList(payload) {
  const list = Array.isArray(payload) ? payload
    : Array.isArray(payload?.components) ? payload.components
      : Array.isArray(payload?.items) ? payload.items
        : [];
  return list.map(normalizedComponent).filter(Boolean);
}

function pairedCell(first, second, firstClass, secondClass) {
  const cell = node("td");
  cell.append(node("span", first, firstClass), node("span", second, "table-detail " + (secondClass || "")));
  return cell;
}

function firstDisplay(...values) {
  return values.find(value => typeof value === "string" && value.trim()) || "";
}

function harnessLabel(record) {
  const harness = firstDisplay(record.harnessName, record.harness);
  return harness ? "软件 " + harness : "";
}

const phaseLabels = {
  waiting: ["等待首字", "neutral"],
  "waiting-model": ["等待首字", "neutral"],
  thinking: ["思考中", "positive"],
  streaming: ["生成中", "positive"],
  tool: ["执行工具", "positive"],
  retrying: ["重试中", "warning"],
  subagent: ["子代理中", "positive"],
  background: ["后台任务", "neutral"],
  running: ["运行中", "positive"],
  completed: ["已完成", "neutral"],
  failed: ["已失败", "warning"],
};

function formatClockSeconds(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const total = Math.floor(seconds);
  if (total < 60) return total + "s";
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  if (mins < 60) return mins + "m " + String(secs).padStart(2, "0") + "s";
  const hours = Math.floor(mins / 60);
  return hours + "h " + String(mins % 60).padStart(2, "0") + "m";
}

function phaseBadge(record) {
  if (!record || typeof record !== "object") return null;
  const parts = [];
  let tone = "neutral";
  if (typeof record.phase === "string" && record.phase) {
    const [text, pTone] = Object.hasOwn(phaseLabels, record.phase) ? phaseLabels[record.phase] : [record.phase, "neutral"];
    tone = pTone;
    parts.push(record.phaseDetail ? `${text}：${record.phaseDetail}` : text);
  }
  if (Number.isInteger(record.step) && record.step > 0) {
    parts.push(Number.isInteger(record.maxSteps) && record.maxSteps >= record.step
      ? `步骤 ${record.step}/${record.maxSteps}`
      : `步骤 ${record.step}`);
  }
  if (Number.isInteger(record.elapsedSeconds) && record.elapsedSeconds >= 0) {
    parts.push("用时 " + formatClockSeconds(record.elapsedSeconds));
  }
  if (!parts.length) return null;
  const badge = node("span", parts.join(" · "), "phase-badge");
  badge.dataset.tone = tone;
  return badge;
}

function stallBadge(record) {
  if (!record || record.stallSuspected !== true) return null;
  const dur = Number.isInteger(record.silentSeconds) ? `（静默 ${formatClockSeconds(record.silentSeconds)}）` : "";
  const badge = node("span", `疑似静默断流${dur} · 仅预警`, "stall-badge");
  badge.setAttribute("title", "超过 90 秒未检测到新输出或步骤推进；仅展示只读预警，不会自动强杀或取消宿主原生任务。");
  return badge;
}

function activityTrailNode(trail) {
  if (!Array.isArray(trail) || !trail.length) return null;
  const list = node("ul", undefined, "activity-trail");
  for (const item of trail.slice(-6)) {
    if (!item || typeof item !== "object" || !item.label) continue;
    const chip = node("li", undefined, "activity-chip");
    chip.dataset.status = item.status || "unknown";
    const dur = item.status === "running"
      ? "执行中"
      : (Number.isInteger(item.durationMs) ? (item.durationMs < 1000 ? `${item.durationMs}ms` : `${(item.durationMs / 1000).toFixed(1)}s`) : "");
    chip.append(node("span", item.label));
    if (dur) chip.append(node("span", dur));
    list.append(chip);
  }
  return list.children.length ? list : null;
}

function routeBadge(labelValue) {
  if (!labelValue) return null;
  return node("span", labelValue, "selection-badge");
}

function observedModel(record) {
  return firstDisplay(record.actualModel, record.modelSource === "runtime-event" ? record.model : "");
}

function treeModel(record, title = "") {
  const actual = observedModel(record);
  if (actual) return "实际" + (title || "模型") + " · " + actual;
  const model = firstDisplay(record.model);
  if (model) {
    const prefix = record.modelSource === "persistent-metadata" ? "配置记录" : title;
    return prefix ? prefix + " · " + model : model;
  }
  return firstDisplay(record.requestedModel) ? "请求模型 · " + record.requestedModel : "";
}

function modelDetail(record) {
  const requested = firstDisplay(record.requestedModel);
  const actual = observedModel(record);
  const model = firstDisplay(record.model);
  const source = record.routeSource ? label(sourceNames, record.routeSource) : "";
  const parts = [];
  if (requested && requested !== actual) parts.push("请求 " + requested);
  if (actual) parts.push("实际 " + actual);
  else if (model) parts.push(record.modelSource === "persistent-metadata" ? "配置记录 · " + model : "模型 " + model);
  if (source) parts.push("路由 " + source);
  return parts.join(" · ");
}

function modelCell(record) {
  const cell = node("td");
  const primary = firstDisplay(record.actualModel, record.model, record.requestedModel);
  cell.append(node("span", primary || dash, "model-primary"));
  const detail = modelDetail(record);
  if (detail) cell.append(node("span", detail, "table-detail"));
  const badge = routeBadge(record.selectionLabel);
  if (badge) cell.append(badge);
  return cell;
}

function agentRow(agent) {
  const row = node("tr");
  const source = node("td", label(sourceNames, agent.source));
  const harness = harnessLabel(agent);
  if (harness) source.append(node("span", harness, "table-detail"));
  row.append(
    pairedCell(display(agent.agentId), display(agent.role), "identifier"),
    source,
    modelCell(agent),
    pairedCell(display(agent.taskId), display(agent.project), "identifier", "identifier"),
  );
  const status = node("td");
  status.append(statusDot(agent.status));
  const pBadge = phaseBadge(agent);
  if (pBadge) status.append(pBadge);
  const sBadge = stallBadge(agent);
  if (sBadge) status.append(sBadge);
  const unknown = unknownActivityDetail(agent, false);
  if (unknown) status.append(node("span", unknown, "table-detail"));
  row.append(status, pairedCell(dateLabel(agent.startedAt), dateLabel(agent.heartbeatAt)));
  return row;
}

function agentCard(agent) {
  const card = node("li", undefined, "agent-card");
  const heading = node("div", undefined, "agent-card-heading");
  heading.append(node("strong", display(agent.agentId), "identifier"), statusDot(agent.status));
  card.append(
    heading,
    node("p", [label(sourceNames, agent.source), display(agent.role), harnessLabel(agent)].filter(Boolean).join(" · "), "detail"),
    node("p", modelDetail(agent) || "模型信息待请求事件补充", "detail"),
    node("p", "任务 " + display(agent.taskId), "detail"),
    node("p", "项目 " + display(agent.project), "detail"),
    node("p", "开始 " + dateLabel(agent.startedAt) + " · 最近心跳 " + dateLabel(agent.heartbeatAt), "detail"),
  );
  const pBadge = phaseBadge(agent);
  if (pBadge) card.append(pBadge);
  const sBadge = stallBadge(agent);
  if (sBadge) card.append(sBadge);
  const trail = activityTrailNode(agent.recentActivity);
  if (trail) card.append(trail);
  const unknown = unknownActivityDetail(agent, false);
  if (unknown) card.append(node("p", unknown, "detail"));
  const badge = routeBadge(agent.selectionLabel);
  if (badge) card.append(badge);
  return card;
}

function renderAgents() {
  if (!state.snapshot) return;
  const query = el("agent-search").value.trim().toLocaleLowerCase();
  const agents = state.snapshot.agents.filter(agent => {
    if (state.source && agent.source !== state.source) return false;
    return !query || [
      agent.agentId, agent.role, agent.harness, agent.harnessName, agent.model, agent.requestedModel,
      agent.actualModel, agent.routeSource, agent.selectionLabel,
      agent.taskId, agent.project,
    ]
      .some(value => typeof value === "string" && value.toLocaleLowerCase().includes(query));
  });
  el("result-count").textContent = numberFormat.format(agents.length) + " 条记录";
  el("agent-rows").replaceChildren(...agents.map(agentRow));
  el("agent-table-frame").hidden = agents.length === 0;
  const emptyMessage = state.source || query ? "没有符合当前筛选的子代理。" : "当前没有子代理运行记录。";
  showCollection("agent-cards", "agents-empty", agents.map(agentCard), emptyMessage);
  renderProjectTree(state.snapshot, { query, source: state.source });
}

function pathName(path) {
  return typeof path === "string" ? path.split(/[\\/]/).filter(Boolean).pop() || path : "未关联项目";
}

function projectTree(data) {
  if (Array.isArray(data.projectTree) && data.projectTree.length) return data.projectTree;
  const projects = (data.projects || []).map(project => ({
    ...project, name: project.label || pathName(project.path), chats: [],
  }));
  for (const agent of data.agents || []) {
    let project = projects.find(item => item.path === agent.project);
    if (!project) {
      project = { name: pathName(agent.project), path: agent.project, chats: [] };
      projects.push(project);
    }
    const suffix = "--" + agent.agentId;
    const task = agent.sessionId || (agent.taskId?.endsWith(suffix)
      ? agent.taskId.slice(0, -suffix.length) : agent.taskId) || "unassociated";
    let chat = project.chats.find(item => item.sessionId === task);
    if (!chat) {
      chat = { sessionId: task, title: agent.chatTitle || agent.taskTitle || task,
        status: "unobserved", agents: [] };
      project.chats.push(chat);
    }
    chat.agents.push(agent);
  }
  return projects;
}

function liveAgent(agent) {
  return ["active", "working", "running"].includes(agent.status);
}

function chatActivity(chat) {
  if (chat.activityBucket === "active") return true;
  if (chat.activityBucket === "inactive") return false;
  if (["active", "working", "running"].includes(chat.status)) return true;
  return (Array.isArray(chat.agents) ? chat.agents : []).some(liveAgent);
}

function totalAgents(chat) {
  const visible = Array.isArray(chat.agents) ? chat.agents.length : 0;
  return Number.isSafeInteger(chat.totalAgents) && chat.totalAgents >= visible ? chat.totalAgents : visible;
}

function rememberProjectGroups() {
  for (const id of ["project-agents", "overview-projects"]) {
    for (const group of el(id).children) {
      if (group.dataset.projectKey) state.projectOpen.set(group.dataset.projectKey, group.open);
      if (group.dataset.activityKey) state.activityOpen.set(group.dataset.activityKey, group.open);
      for (const child of group.children) {
        if (child.dataset.projectKey) state.projectOpen.set(child.dataset.projectKey, child.open);
        for (const project of child.children || []) {
          if (project.dataset.projectKey) state.projectOpen.set(project.dataset.projectKey, project.open);
        }
      }
    }
  }
}

function projectAgent(agent) {
  const row = node("li", undefined, "tree-agent");
  const identity = node("div", undefined, "tree-agent-identity");
  identity.append(node("span", firstDisplay(agent.agentName, agent.agentNickname, agent.agentId) || "未命名子代理", "tree-agent-name"));
  if (agent.role) identity.append(node("span", agent.role, "tree-agent-role"));
  const pBadge = phaseBadge(agent);
  if (pBadge) identity.append(pBadge);
  const sBadge = stallBadge(agent);
  if (sBadge) identity.append(sBadge);
  const trail = activityTrailNode(agent.recentActivity);
  if (trail) identity.append(trail);
  const unknown = unknownActivityDetail(agent);
  if (unknown) identity.append(node("span", unknown, "tree-agent-role"));
  const model = node("div", undefined, "tree-agent-model");
  model.append(node("span", treeModel(agent) || "模型尚未记录", "identifier"));
  const harness = harnessLabel(agent);
  if (harness) model.append(node("span", harness, "tree-agent-role"));
  const badge = routeBadge(agent.selectionLabel);
  if (badge) model.append(badge);
  row.append(identity, model, statusDot(agent.status || "unobserved"));
  return row;
}

function projectGroup(project, index, compact = false, bucket = "active") {
  const group = node("details", undefined, "project-group");
  const chats = Array.isArray(project.chats) ? project.chats : [];
  const agents = chats.flatMap(chat => Array.isArray(chat.agents) ? chat.agents : []);
  const activeChats = chats.filter(chatActivity).length;
  const active = agents.filter(liveAgent).length;
  const key = (compact ? "overview:" : "agents:") + bucket + ":"
    + (project.id || project.path || project.name || "unassociated");
  group.dataset.projectKey = key;
  group.open = state.projectOpen.has(key) ? state.projectOpen.get(key) : bucket === "active";
  const summary = node("summary", undefined, "project-group-heading");
  const identity = node("span", undefined, "project-group-identity");
  identity.append(node("strong", project.name || project.label || pathName(project.path)));
  if (project.path) identity.append(node("span", project.path, "project-group-path identifier"));
  const total = chats.reduce((count, chat) => count + totalAgents(chat), 0);
  const activeModels = [...new Set(chats.filter(chatActivity).map(c => c.actualModel || c.model || c.requestedModel).filter(Boolean))];
  const summaryParts = [
    chats.length + " 个任务",
    activeChats + " 个活跃任务",
    total + " 个已关联子代理",
  ];
  if (active) summaryParts.push(active + " 个运行中");
  if (activeModels.length) summaryParts.push("模型 " + activeModels.slice(0, 2).join(", "));
  summary.append(identity, node("span", summaryParts.join(" · "), "project-group-count"));
  group.append(summary);
  const visibleChats = compact ? chats.slice(0, 2) : chats;
  for (const chat of visibleChats) {
    const section = node("section", undefined, "task-group");
    const heading = node("div", undefined, "task-group-heading");
    const title = node("div");
    title.append(node("h3", chat.title || chat.name || "未命名聊天任务"));
    const detail = [treeModel(chat, "主模型"), harnessLabel(chat)].filter(Boolean).join(" · ");
    if (detail) title.append(node("p", detail, "task-model identifier"));
    const unknown = unknownActivityDetail(chat);
    if (unknown) title.append(node("p", unknown, "task-model"));
    const chatPhase = phaseBadge(chat);
    if (chatPhase) title.append(chatPhase);
    const chatStall = stallBadge(chat);
    if (chatStall) title.append(chatStall);
    const chatTrail = activityTrailNode(chat.recentActivity);
    if (chatTrail) title.append(chatTrail);
    heading.append(title, statusDot(chat.status || "unobserved"));
    section.append(heading);
    const children = Array.isArray(chat.agents) ? chat.agents : [];
    const shown = compact ? children.slice(0, 3) : children;
    const childTotal = totalAgents(chat);
    section.append(node("p", "共 " + childTotal + " 个子代理 · 当前展示 " + shown.length + " 个", "task-empty"));
    if (shown.length) {
      const list = node("ul", undefined, "tree-agent-list");
      list.append(...shown.map(projectAgent));
      section.append(list);
    } else {
      const msg = chatActivity(chat)
        ? "当前由主对话直接执行，暂未派发子代理（调用子代理时会自动挂在下方）。"
        : "尚未观测到该任务的子代理；接入运行事件后会自动显示。";
      section.append(node("p", msg, "task-empty"));
    }
    if (compact && children.length > shown.length) section.append(node("p", "另有 " + (children.length - shown.length) + " 个子代理，可在子代理页查看。", "task-empty"));
    if (chat.agentsTruncated) section.append(node("p", "采集展示数量已达上限，仅展示最近记录；总数包含全部关联子代理。", "task-empty"));
    group.append(section);
  }
  if (!chats.length) group.append(node("p", "项目已登记，尚未取得关联聊天与子代理记录。", "task-empty"));
  if (compact && chats.length > visibleChats.length) {
    const more = node("a", "查看该项目的全部任务 →", "tree-more");
    more.href = "#agents";
    group.append(more);
  }
  return group;
}

function splitProjectsByActivity(projects) {
  const active = [];
  const inactive = [];
  for (const project of projects) {
    const chats = Array.isArray(project.chats) ? project.chats : [];
    const activeChats = chats.filter(chatActivity);
    const inactiveChats = chats.filter(chat => !chatActivity(chat));
    if (activeChats.length) active.push({ ...project, chats: activeChats });
    if (inactiveChats.length || !activeChats.length) inactive.push({ ...project, chats: inactiveChats });
  }
  return { active, inactive };
}

function activityGroup(bucket, projects, compact = false, filtered = false) {
  const group = node("details", undefined, "activity-group activity-" + bucket);
  const locationKey = compact ? "overview" : "agents";
  const key = locationKey + ":" + bucket;
  group.dataset.activityKey = key;
  group.open = state.activityOpen.has(key) ? state.activityOpen.get(key) : bucket === "active";
  const shownProjects = compact && bucket === "inactive" ? projects.slice(0, 4) : projects;
  const chatCount = shownProjects.reduce((count, project) =>
    count + (Array.isArray(project.chats) ? project.chats.length : 0), 0);
  const summary = node("summary", undefined, "activity-group-heading");
  summary.append(node("h3", (bucket === "active" ? "活跃任务" : "不活跃任务")
    + " · 当前展示 " + numberFormat.format(shownProjects.length) + " 项 · "
    + numberFormat.format(chatCount) + " 个任务", "activity-group-title"));
  group.append(summary);
  const content = node("div", undefined, "activity-group-content");
  content.append(...shownProjects.map((project, index) => projectGroup(project, index, compact, bucket)));
  if (!shownProjects.length) {
    const message = bucket === "active"
      ? filtered ? "没有符合当前筛选的活跃任务。" : "当前未观测到活跃任务。状态未知、等待中或未接入的任务会保留在不活跃任务组。"
      : filtered ? "没有符合当前筛选的不活跃任务。" : "当前未观测到不活跃任务。";
    content.append(node("p", message, "activity-empty"));
  }
  if (compact && bucket === "inactive" && projects.length > shownProjects.length) {
    content.append(node("p", "首页仅展示前 4 个不活跃项目；完整项目与聊天树可在“子代理”页查看。", "activity-note"));
  }
  group.append(content);
  return group;
}

function renderActivityTree(containerId, emptyId, projects, compact = false, filtered = false) {
  const split = splitProjectsByActivity(projects);
  const container = el(containerId);
  container.replaceChildren(activityGroup("active", split.active, compact, filtered),
    activityGroup("inactive", split.inactive, compact, filtered));
  container.hidden = projects.length === 0;
  const empty = el(emptyId);
  empty.hidden = !container.hidden;
  empty.textContent = filtered ? "没有符合筛选的项目任务。" : "尚未取得项目与聊天关联；接入采集后会在这里按项目显示。";
}

function renderProjectTree(data, { query = "", source = "" } = {}) {
  rememberProjectGroups();
  const all = projectTree(data);
  const matches = (values) => !query || values.some(value => typeof value === "string" && value.toLocaleLowerCase().includes(query));
  const groups = all.map(project => {
    const projectMatch = matches([project.name, project.label, project.path, project.harness, project.harnessName]);
    const chats = (project.chats || []).map(chat => {
      const chatMatch = projectMatch || matches([chat.title, chat.sessionId, chat.harness, chat.harnessName, chat.model, chat.actualModel, chat.requestedModel]);
      const agents = (chat.agents || []).filter(agent => (!source || (agent.source || "native") === source)
        && (chatMatch || matches([agent.agentName, agent.agentId, agent.role, agent.harness, agent.harnessName, agent.model, agent.actualModel, agent.requestedModel])));
      const chatSource = chat.source || project.source || "native";
      return { ...chat, activityBucket: chatActivity(chat) ? "active" : "inactive", agents,
        visible: agents.length > 0 || ((!source || chatSource === source) && chatMatch) };
    }).filter(chat => chat.visible);
    return { ...project, chats, visible: chats.length > 0 || (!source && projectMatch && !(project.chats || []).length) };
  }).filter(project => project.visible);
  renderActivityTree("project-agents", "project-agents-empty", groups, false, Boolean(query || source));
  renderActivityTree("overview-projects", "overview-projects-empty", all, true, false);
  const childCount = groups.reduce((total, project) => total + project.chats.reduce((count, chat) => count + chat.agents.length, 0), 0);
  const split = splitProjectsByActivity(groups);
  el("result-count").textContent = "活跃 " + numberFormat.format(split.active.length)
    + " · 不活跃 " + numberFormat.format(split.inactive.length)
    + " · 当前展示 " + numberFormat.format(childCount) + " 个子代理";
  for (const id of ["project-tree-scope", "overview-project-scope"]) {
    el(id).textContent = typeof data.projectTreeMeta?.note === "string" ? data.projectTreeMeta.note : "";
    el(id).hidden = !el(id).textContent;
  }
}

function recentAgent(agent) {
  const row = node("li", undefined, "recent-row");
  const identity = node("div");
  const title = agent.isTopTurn
    ? (firstDisplay(agent.title, agent.sessionId) || "未命名任务")
    : firstDisplay(agent.agentName, agent.role, agent.agentId);
  const subtitleParts = [
    agent.isTopTurn ? "顶层主对话" : label(sourceNames, agent.source),
    modelDetail(agent) || display(agent.model),
    harnessLabel(agent),
  ].filter(Boolean);
  identity.append(
    node("h3", display(title), "identifier"),
    node("p", subtitleParts.join(" · "), "detail"),
  );
  const pBadge = phaseBadge(agent);
  if (pBadge) identity.append(pBadge);
  const sBadge = stallBadge(agent);
  if (sBadge) identity.append(sBadge);
  const unknown = unknownActivityDetail(agent);
  if (unknown) identity.append(node("p", unknown, "detail"));
  const badge = routeBadge(agent.selectionLabel);
  if (badge) identity.append(badge);
  row.append(identity, statusDot(agent.status));
  return row;
}

function entryRow(name, children) {
  const row = node("div", undefined, "status-row");
  const value = node("dd");
  value.append(children);
  row.append(node("dt", name, "breakable"), value);
  return row;
}

function coverageRow(source, observed) {
  const text = observed === true ? "有记录入口" : observed === false ? "暂无记录入口" : display(observed);
  const detail = node("span", text, "status-dot");
  detail.dataset.tone = observed === true ? "positive" : "neutral";
  return entryRow(label(sourceNames, source), detail);
}

const componentRuntimeNames = {
  running: ["正在运行", "positive"],
  idle: ["当前空闲", "neutral"],
  "not-observed": ["尚未观测到任务", "neutral"],
  unknown: ["状态待确认", "neutral"],
  waiting: ["等待结果", "warning"],
};

function componentRow(key, component) {
  const stateLine = node("div", undefined, "component-state-line");
  const capability = node("span", component?.capability === "available" ? "组件可用" : "组件可用性待确认", "component-capability");
  capability.dataset.tone = component?.capability === "available" ? "positive" : "neutral";
  stateLine.append(capability);
  if (Object.hasOwn(componentRuntimeNames, component?.runtimeStatus)) {
    const [text, tone] = componentRuntimeNames[component.runtimeStatus];
    const runtime = node("span", text, "component-runtime");
    runtime.dataset.tone = tone;
    stateLine.append(runtime);
  } else {
    stateLine.append(statusDot(component?.status));
  }
  if (Number.isSafeInteger(component?.activeAgents)) {
    stateLine.append(node("span", "运行任务 " + numberFormat.format(component.activeAgents), "component-leases"));
  }
  if (Number.isSafeInteger(component?.activeRuns) && (key === "team" || component.activeRuns > 0)) {
    const text = component.activeRuns > 0 ? "正在运行 · " + numberFormat.format(component.activeRuns) + " 个流程" : "运行流程 0";
    const runs = node("span", text, "component-runs");
    runs.dataset.tone = component.activeRuns > 0 ? "positive" : "neutral";
    stateLine.append(runs);
  }
  const row = entryRow(label(componentNames, key), stateLine);
  if (component?.source) {
    const name = row.querySelector("dt");
    name.append(node("span", display(component.source), "table-detail identifier"));
  }
  return row;
}

function projectRow(project, complete) {
  const row = node("li", undefined, "project-row");
  const activeAgents = Number.isSafeInteger(project.activeAgents) ? project.activeAgents : 0;
  const activeTurns = Number.isSafeInteger(project.activeTurns) ? project.activeTurns : 0;
  if (activeAgents + activeTurns > 0) row.dataset.state = "active";
  const identity = node("div");
  const related = state.snapshot?.projectTree?.find(item => item.path && String(item.path).toLocaleLowerCase() === String(project.path).toLocaleLowerCase());
  const title = project.label || related?.name || pathName(project.path);
  identity.append(node("p", display(title), "project-title"));
  if (title !== project.path) identity.append(node("p", display(project.path), "identifier"));
  const routes = Array.isArray(project.routes) ? project.routes.filter(route => typeof route === "string") : [];
  const routeSummary = routes.length ? routes.map(route => label(sourceNames, route)).join(" · ") : "暂无路由记录";
  const models = Object.entries(project.models || {})
    .sort((first, second) => second[1] - first[1])
    .map(([model, count]) => model + " ×" + count);
  const detail = node("div", undefined, "project-summary");
  const turns = observedCount(project.activeTurns, complete);
  const agents = observedCount(project.activeAgents, complete);
  detail.append(
    node("strong", "顶层任务 " + turns + " · 活跃子代理 " + agents, "project-count"),
    node("span", modelDetail(project) || (models.length ? "模型 " + models.join(" · ") : "暂无模型记录"), "project-routes breakable"),
    node("span", "路由 " + routeSummary, "project-routes breakable"),
  );
  const harness = harnessLabel(project);
  if (harness) detail.append(node("span", harness, "project-routes breakable"));
  row.append(identity, detail);
  return row;
}

function renderHostSources(sources) {
  const labels = { "not-running": "未运行", "not-installed": "未安装", unsupported: "未取得实时状态", error: "读取失败" };
  const rows = (Array.isArray(sources) ? sources : []).map(source => {
    const row = node("div", undefined, "host-source-card");
    const status = source.status === "stale" ? "采集已过期" : source.status === "connected" ? "已连接" : labels[source.availability] || "未连接";
    row.append(node("dt", source.harnessName || source.harness), node("dd", status, "secondary"));
    if (source.reason) row.append(node("dd", source.reason, "secondary"));
    if (source.observedAt) row.append(node("dd", "最近采集 " + dateLabel(source.observedAt), "secondary"));
    return row;
  });
  showCollection("host-sources", "host-sources-empty", rows, "尚未取得软件采集状态。");
}

function quotaPillNode(winLabel, bucket) {
  const pct = Number.isFinite(bucket?.pct) ? bucket.pct : null;
  const pill = node("span", undefined, "quota-pill");
  pill.dataset.tone = bucket?.tone || "unknown";
  pill.append(
    node("span", winLabel),
    node("strong", pct !== null ? `${pct}%` : (bucket?.isReset ? "已重置" : dash)),
  );
  if (pct !== null) {
    const bar = node("span", undefined, "quota-pill-bar");
    if (bar.style) bar.style.width = `${Math.max(0, Math.min(100, pct))}%`;
    pill.append(bar);
  }
  return pill;
}

function quotaGroupsNode(hn) {
  const groups = Object.values(hn?.groups || {});
  if (!groups.length) return null;
  const list = node("div", undefined, "quota-group-list");
  for (const group of groups) {
    const gRow = node("div", undefined, "quota-group-row");
    const gLabel = node("div", undefined, "quota-group-label");
    gLabel.append(node("span", group.label || group.group));
    if (group.weeklyTight) {
      const tight = node("span", "周限吃紧", "quota-tight-note");
      tight.dataset.tone = group.displayTone || "warning";
      gLabel.append(tight);
    }
    gRow.append(gLabel);
    const pills = node("div", undefined, "quota-pill-row");
    if (group.fiveHour) pills.append(quotaPillNode("5h", group.fiveHour));
    if (group.weekly) pills.append(quotaPillNode("周", group.weekly));
    gRow.append(pills);
    list.append(gRow);
  }
  return list;
}

function buildGatewayQuotaCard(gw) {
  if (!gw || !gw.configured) return null;
  const gwCard = node("article", undefined, "quota-card");
  const gwHead = node("div", undefined, "quota-card-head");
  gwHead.append(node("strong", "本地网关 (WorkBuddy2API / Codex)"));
  const gwStateText = gw.accountsReady === 0 ? "无就绪账号" : (gw.tone === "warning" ? "限流/到期提醒" : (gw.available ? "可用" : "离线/未连通"));
  const gwState = node("span", gwStateText, "status-dot");
  gwState.dataset.tone = gw.tone === "critical" ? "negative" : (gw.tone === "warning" ? "warning" : (gw.tone === "ok" ? "positive" : "neutral"));
  gwHead.append(gwState);
  gwCard.append(gwHead);
  const gwLines = [];
  if (gw.accountsReady != null) gwLines.push(`就绪账号 ${gw.accountsReady}`);
  if (gw.rateLimited10m != null) gwLines.push(`10m 限流 ${gw.rateLimited10m}`);
  if (gw.expiringPriority != null) gwLines.push(`即将到期 ${gw.expiringPriority}`);
  if (gw.balance && gw.balance.remainingPct != null) gwLines.push(`余额 ${Math.round(gw.balance.remainingPct)}%`);
  gwCard.append(node("p", gwLines.length ? gwLines.join(" · ") : (gw.reason || "暂未采集到网关状态"), "detail"));
  return gwCard;
}

function buildCustomPoolCard(cp) {
  if (!cp) return null;
  const cpCard = node("article", undefined, "quota-card");
  const cpHead = node("div", undefined, "quota-card-head");
  cpHead.append(node("strong", "自定义 API 池"));
  const cpText = cp.enabledProviders > 0 ? `${cp.enabledProviders} 渠道 / ${cp.enabledModels || 0} 模型` : "未启用";
  const cpState = node("span", cpText, "status-dot");
  cpState.dataset.tone = cp.tone === "critical" ? "negative" : (cp.tone === "warning" ? "warning" : (cp.tone === "ok" ? "positive" : "neutral"));
  cpHead.append(cpState);
  cpCard.append(cpHead);
  const cpDetail = cp.blockedProviders > 0
    ? `其中 ${cp.blockedProviders} 个渠道认证受阻`
    : (cp.degradedProviders > 0 ? `其中 ${cp.degradedProviders} 个渠道存在冷却降级` : (cp.enabledProviders > 0 ? "自定义 API 已启用，默认与当前宿主本地模型混合路由" : "未启用自定义 API 时默认仅走当前宿主本地模型"));
  cpCard.append(node("p", cpDetail, "detail"));
  return cpCard;
}

function renderQuotaSummary(quotaSummary) {
  const cards = [];
  if (quotaSummary && typeof quotaSummary === "object") {
    const hn = quotaSummary.hostNative || {};
    const hnCard = node("article", undefined, "quota-card");
    const hnHead = node("div", undefined, "quota-card-head");
    const hostLabel = hn.currentHostName ? `宿主原生 (${hn.currentHostName})` : "宿主原生 (Antigravity)";
    hnHead.append(node("strong", hostLabel));
    const hnState = node("span", hn.minPct != null ? `最低 ${hn.minPct}%` : (hn.available ? "等待新采样" : "未检测到采样"), "status-dot");
    hnState.dataset.tone = hn.overallTone === "critical" ? "negative" : (hn.overallTone === "warning" ? "warning" : (hn.overallTone === "ok" ? "positive" : "neutral"));
    hnHead.append(hnState);
    hnCard.append(hnHead);
    const groupList = quotaGroupsNode(hn);
    if (groupList) {
      hnCard.append(groupList);
    } else {
      hnCard.append(node("p", "未读到 Powertools quota-samples.json 采样。", "detail"));
    }
    cards.push(hnCard);

    const gwCard = buildGatewayQuotaCard(quotaSummary.localGateway);
    if (gwCard) cards.push(gwCard);

    const cpCard = buildCustomPoolCard(quotaSummary.customPool);
    if (cpCard) cards.push(cpCard);
  }
  showCollection("overview-quota", "overview-quota-empty", cards, "尚未读取到多池额度样本。");
}

function renderSnapshot(data) {
  const collection = nativeCollection(data);
  const complete = collection.status === "connected" && (collection.complete === true || collection.complete === undefined);
  for (const field of countFields) {
    const key = field.dataset.count;
    const value = observedCount(data.counts[key], complete || !nativeDependentCounts.has(key));
    field.textContent = value;
    field.toggleAttribute("data-missing", value === dash);
  }
  renderNativeCollection(collection, complete);
  renderQuotaSummary(data.quotaSummary);
  renderHostSources(data.hostSources);

  const treeTitles = new Map();
  for (const proj of projectTree(data)) {
    for (const chat of (proj.chats || [])) {
      if (chat.sessionId && chat.title) treeTitles.set(chat.sessionId, chat.title);
    }
  }
  const activeAgentIds = new Set((data.agents || []).map(a => a.agentId).filter(Boolean));
  const liveTurnItems = (Array.isArray(data.activeTurnDetails) ? data.activeTurnDetails : [])
    .filter(t => t && !activeAgentIds.has(t.sessionId))
    .map(t => ({
      ...t,
      isTopTurn: true,
      agentId: t.sessionId,
      title: firstDisplay(treeTitles.get(t.sessionId), t.title, t.sessionId),
      source: t.routeSource === "antigravity-host" ? "host" : (t.source || "native"),
    }));
  const completedRecent = (Array.isArray(data.recentCompletedAgents) ? data.recentCompletedAgents : [])
    .filter(a => a && !activeAgentIds.has(a.agentId));
  const combinedRecent = [...(data.agents || []), ...liveTurnItems, ...completedRecent]
    .sort((first, second) => {
      const rank = item => (liveAgent(item) ? 0 : item.status === "waiting" ? 1 : item.status === "unknown" ? 3 : 2);
      return rank(first) - rank(second)
        || (Date.parse(second.endedAt || second.heartbeatAt || second.updatedAt || 0) || 0)
          - (Date.parse(first.endedAt || first.heartbeatAt || first.updatedAt || 0) || 0);
    })
    .slice(0, 8);
  showCollection("recent-agents", "recent-empty", combinedRecent.map(recentAgent), "当前没有活跃任务或子代理运行记录。");

  const coverage = Object.entries(data.coverage || {}).map(([source, observed]) => coverageRow(source, observed));
  showCollection("coverage", "coverage-empty", coverage, "快照中暂无记录范围。");

  const projects = [...data.projects].sort((first, second) => {
    const firstActive = (first.activeTurns || 0) + (first.activeAgents || 0);
    const secondActive = (second.activeTurns || 0) + (second.activeAgents || 0);
    return secondActive - firstActive || String(first.path).localeCompare(String(second.path), "zh-CN");
  });
  showCollection("project-list", "projects-empty", projects.map(project => projectRow(project, complete)),
    "当前没有可见的本机项目；失效路径和系统临时目录会被隐藏。");

  const components = Object.entries(data.components || {}).map(([key, component]) => componentRow(key, component));
  showCollection("components", "components-empty", components, "快照中暂无组件状态。");

  el("hub-root").textContent = display(data.hubRoot);
  el("state-dir").textContent = display(data.stateDir);
  renderAgents();
}

function safeExternalUrl(value) {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : "";
  } catch {
    return "";
  }
}

function formatValue(value) {
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.filter(item => typeof item === "string").join(" · ");
  if (typeof value === "object" && value !== null) return JSON.stringify(value);
  return display(value);
}

function metadataItem(term, value, className) {
  const wrapper = node("div", undefined, "component-meta-item");
  wrapper.append(node("dt", term), node("dd", value, className));
  return wrapper;
}

function componentStatus(component) {
  if (component.policy === "ignored"
      || component.updateStatus === "ignored"
      || (component.ignoredCommit && component.latestCommit
        && component.ignoredCommit === component.latestCommit)) {
    return ["已忽略更新", "neutral"];
  }
  if (component.updateAvailable === true
      || component.updateStatus === "available"
      || component.updateStatus === "update_available") {
    return ["有可适配更新", "warning"];
  }
  if (component.updateAvailable === false
      || component.updateStatus === "up_to_date"
      || component.updateStatus === "current") {
    return ["已是最新", "positive"];
  }
  if (component.updateStatus === "error" || component.updateStatus === "failed") {
    return ["检查失败", "negative"];
  }
  return component.lastCheckedAt ? ["已检查，待核对", "neutral"] : ["尚未检查", "neutral"];
}

function componentStatusBadge(component) {
  const [text, tone] = componentStatus(component);
  const badge = node("span", text, "component-status");
  badge.dataset.tone = tone;
  return badge;
}

function componentStateBadge(text, tone = "neutral") {
  const badge = node("span", text, "component-state-badge");
  badge.dataset.tone = tone;
  return badge;
}

function componentStateBadges(component) {
  const badges = node("div", undefined, "component-state-badges");
  if (component.vendored) badges.append(componentStateBadge("源码已留仓", "positive"));
  if (component.marketplaceVisible) badges.append(componentStateBadge("市场可见", "positive"));
  if (component.installed) {
    badges.append(componentStateBadge(
      component.installedVersion ? "已安装 " + component.installedVersion : "已安装",
      "positive",
    ));
  } else if (component.marketplaceVisible) {
    badges.append(componentStateBadge("未检测到安装"));
  }
  if (component.hasHooks) {
    badges.append(componentStateBadge(
      component.hookTrust === "unknown" ? "Hook 已声明 · 信任未知" : "Hook 已声明",
      component.hookTrust === "unknown" ? "warning" : "neutral",
    ));
  }
  if (component.hasMcp) {
    badges.append(componentStateBadge(
      component.mcpEnabled === "unknown" ? "MCP 已声明 · 启用未验证" : "MCP 已声明",
      component.mcpEnabled === "unknown" ? "warning" : "neutral",
    ));
  }
  if (component.actualRun || component.runtimeObserved) {
    badges.append(componentStateBadge("有实际运行记录", "positive"));
  } else if (component.vendored || component.installed) {
    badges.append(componentStateBadge("尚无实际运行记录"));
  }
  return badges;
}

function releaseNotes(content) {
  if (Array.isArray(content)) {
    const list = node("ul", undefined, "component-detail-list");
    for (const item of content) list.append(node("li", formatValue(item)));
    return list;
  }
  if (content && typeof content === "object") {
    const list = node("dl", undefined, "component-detail-groups");
    for (const [name, value] of Object.entries(content)) {
      list.append(node("dt", name), node("dd", formatValue(value)));
    }
    return list;
  }
  return node("p", display(content), "component-prose");
}

function appendDiffList(category, value) {
  const section = node("section", undefined, "component-diff-group");
  section.append(node("h5", category));

  if (Array.isArray(value)) {
    const list = node("ul", undefined, "component-detail-list");
    for (const item of value) {
      if (item && typeof item === "object") {
        const file = firstPresent(item, ["path", "file", "name"]) || "未命名文件";
        const status = firstPresent(item, ["status", "change", "kind"]);
        list.append(node("li", status ? file + " · " + status : file, "identifier"));
      } else {
        list.append(node("li", formatValue(item), "identifier"));
      }
    }
    section.append(list);
    return section;
  }

  if (value && typeof value === "object") {
    const list = node("dl", undefined, "component-detail-groups");
    for (const [kind, files] of Object.entries(value)) {
      list.append(node("dt", kind), node("dd", formatValue(files), "identifier"));
    }
    section.append(list);
    return section;
  }

  section.append(node("p", formatValue(value)));
  return section;
}

function componentDiffs(content) {
  const container = node("div", undefined, "component-diffs");
  if (Array.isArray(content)) {
    const grouped = new Map();
    for (const item of content) {
      const category = item && typeof item === "object"
        ? firstPresent(item, ["category", "group", "area"]) || "变更文件"
        : "变更文件";
      if (!grouped.has(category)) grouped.set(category, []);
      grouped.get(category).push(item);
    }
    for (const [category, items] of grouped) container.append(appendDiffList(category, items));
    return container;
  }
  if (content && typeof content === "object") {
    for (const [category, value] of Object.entries(content)) container.append(appendDiffList(category, value));
    return container;
  }
  container.append(node("p", formatValue(content), "component-prose"));
  return container;
}

function releaseLink(component) {
  const url = safeExternalUrl(component.releaseUrl);
  if (!url) return null;
  const link = node("a", "查看上游发布与差异", "text-action component-release-link");
  link.href = url;
  link.target = "_blank";
  link.rel = "noreferrer noopener";
  return link;
}

function impactContent(content) {
  if (Array.isArray(content)) {
    const list = node("ul", undefined, "component-detail-list");
    for (const item of content) list.append(node("li", formatValue(item)));
    return list;
  }
  return node("p", formatValue(content), "component-prose");
}

function licenseImpactContent(impact) {
  const details = node("dl", undefined, "component-detail-groups");
  const add = (name, value, identifier = false) => {
    details.append(
      node("dt", name),
      node("dd", display(value), identifier ? "identifier" : ""),
    );
  };
  const current = impact && typeof impact === "object" && impact.current && typeof impact.current === "object"
    ? impact.current
    : {};
  const latest = impact && typeof impact === "object" && impact.latest && typeof impact.latest === "object"
    ? impact.latest
    : {};
  add("变化结果", impact?.changed === true ? "许可证或版权声明发生变化" : "未检测到许可证或版权声明变化");
  add("当前许可证", firstPresent(current, ["license", "standaloneLicense"]));
  add("最新许可证", firstPresent(latest, ["license", "standaloneLicense"]));
  add("当前许可证文件", current.licenseFile, true);
  add("最新许可证文件", latest.licenseFile, true);
  add("当前 SHA-256", current.licenseSha256, true);
  add("最新 SHA-256", latest.licenseSha256, true);
  add("当前 NOTICE", current.noticeFile, true);
  add("最新 NOTICE", latest.noticeFile, true);
  add("当前 NOTICE SHA-256", current.noticeSha256, true);
  add("最新 NOTICE SHA-256", latest.noticeSha256, true);
  return details;
}

function componentDetail(labelText, content) {
  const section = node("section", undefined, "component-detail");
  section.append(node("h4", labelText), content);
  return section;
}

function componentActionButton(action, labelText, component, className = "") {
  const button = node("button", labelText, className);
  button.type = "button";
  button.dataset.componentAction = action;
  button.dataset.componentId = component.id;
  button.disabled = Boolean(state.componentBusy);
  return button;
}

function componentActions(component) {
  const actions = node("div", undefined, "component-actions");
  actions.append(componentActionButton("check", "检查更新", component));

  const canUpdate = component.updateAvailable === true
    || component.updateStatus === "available"
    || component.updateStatus === "update_available";
  const updateButton = componentActionButton(
    "update",
    component.licenseChanged ? "确认许可证后更新" : "应用更新",
    component,
    "primary",
  );
  updateButton.disabled ||= !canUpdate || Boolean(state.componentBusy);
  actions.append(updateButton);

  if (component.latestVersion || component.latestCommit) {
    actions.append(componentActionButton("ignore", "忽略此版本", component));
  }
  if (component.canRollback) {
    actions.append(componentActionButton("rollback", "回退", component));
  }
  return actions;
}

function policyControl(component) {
  const wrapper = node("label", undefined, "component-policy");
  wrapper.append(node("span", "更新策略"));
  const select = node("select");
  select.dataset.componentPolicy = component.id;
  select.disabled = Boolean(state.componentBusy);
  for (const [value, text] of [["manual", "手动更新"], ["auto", "自动更新"], ["ignored", "忽略更新"]]) {
    const option = node("option", text);
    option.value = value;
    option.selected = component.policy === value;
    select.append(option);
  }
  wrapper.append(select);
  return wrapper;
}

function upstreamComponentCard(component) {
  const card = node("article", undefined, "component-card");
  const header = node("header", undefined, "component-card-heading");
  const identity = node("div");
  identity.append(node("h3", display(component.name)), node("p", display(component.purpose), "component-purpose"));
  const statuses = node("div", undefined, "component-card-statuses");
  const stateBadges = componentStateBadges(component);
  statuses.append(componentStatusBadge(component));
  header.append(identity, statuses);

  const metadata = node("dl", undefined, "component-meta");
  const upstreamWrapper = node("div", undefined, "component-meta-item");
  const upstreamValue = node("dd");
  const url = safeExternalUrl(component.upstreamUrl);
  if (url) {
    const upstream = node("a", display(component.upstreamUrl), "identifier component-link");
    upstream.href = url;
    upstream.target = "_blank";
    upstream.rel = "noreferrer noopener";
    upstreamValue.append(upstream);
  } else {
    upstreamValue.append(node("span", display(component.upstreamUrl), "identifier"));
  }
  upstreamWrapper.append(node("dt", "上游地址"), upstreamValue);

  metadata.append(
    upstreamWrapper,
    metadataItem("跟踪分支", display(component.trackRef), "identifier"),
    metadataItem("当前版本", display(component.currentVersion || component.currentCommit), "identifier"),
    metadataItem("最新版本", display(component.latestVersion || component.latestCommit), "identifier"),
    metadataItem("许可证", formatValue(component.license)),
    metadataItem("最近检查", dateLabel(component.lastCheckedAt)),
    metadataItem("最近更新", dateLabel(component.updatedAt)),
  );

  card.append(header);
  const features = node("ul", undefined, "component-features");
  for (const feature of component.features) {
    if (typeof feature === "string" && feature.trim()) features.append(node("li", feature));
  }
  if (features.childElementCount) card.append(features);
  if (component.hubUsage) card.append(node("p", "在任务路由中：" + component.hubUsage, "component-usage"));
  const update = node("section", undefined, "component-update-summary");
  update.append(node("h4", "更新后有什么变化"));
  update.append(node("p", component.updateSummary || "尚未检查上游更新。点击“检查更新”后，这里会显示实际变更与可能影响。"));
  const highlights = node("ul", undefined, "component-highlights");
  for (const item of component.updateHighlights) {
    const text = typeof item === "string" ? item
      : firstDisplay(item?.description, item?.summary, item?.text, item?.title, item?.subject);
    if (text) highlights.append(node("li", text));
  }
  if (highlights.childElementCount) update.append(highlights);
  card.append(update, policyControl(component));
  const technical = node("details", undefined, "component-technical");
  technical.append(node("summary", "来源、版本与接入状态"), metadata);
  if (stateBadges.childElementCount) technical.append(stateBadges);
  card.append(technical);

  const hasDetails = component.releaseUrl !== undefined || component.releaseNotes !== undefined
    || component.diffs !== undefined || component.adaptationImpact !== undefined
    || component.licenseImpact !== undefined || Array.isArray(component.ignoredVersions);
  if (hasDetails) {
    const details = node("details", undefined, "component-update-details");
    details.append(node("summary", "查看更新与适配影响"));
    const upstreamLink = releaseLink(component);
    if (upstreamLink) details.append(componentDetail("上游变更", upstreamLink));
    if (component.releaseNotes !== undefined) details.append(componentDetail("发布说明", releaseNotes(component.releaseNotes)));
    if (component.diffs !== undefined) details.append(componentDetail("分类文件差异", componentDiffs(component.diffs)));
    if (component.adaptationImpact !== undefined) {
      details.append(componentDetail("本地适配影响", impactContent(component.adaptationImpact)));
    }
    if (component.licenseImpact !== undefined) {
      details.append(componentDetail("许可证变化", licenseImpactContent(component.licenseImpact)));
    }
    if (Array.isArray(component.ignoredVersions) && component.ignoredVersions.length) {
      details.append(componentDetail("已忽略版本", impactContent(component.ignoredVersions)));
    }
    card.append(details);
  }

  card.append(componentActions(component));
  return card;
}

function renderUpstreamComponents(message) {
  showCollection(
    "upstream-components",
    "upstream-components-empty",
    state.upstreamComponents.map(upstreamComponentCard),
    message || "当前没有可显示的第三方上游组件。",
  );
}

function componentFeedback(message, tone) {
  const feedback = el("component-feedback");
  feedback.textContent = message;
  feedback.dataset.tone = tone;
  feedback.hidden = false;
}

function responseMessage(payload, fallback) {
  if (payload && typeof payload === "object") {
    const message = firstPresent(payload, ["message", "detail", "error"]);
    if (typeof message === "string" && message.trim()) return message.trim();
  }
  return fallback;
}

async function responsePayload(response) {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

function normalizeReviewSettings(payload) {
  if (!payload || typeof payload !== "object") return null;
  const settings = payload.settings && typeof payload.settings === "object" ? payload.settings : {};
  const mode = settings.mode === "manual" ? "manual" : "auto";
  const model = typeof settings.model === "string" && settings.model.trim() ? settings.model.trim() : null;
  const councilDoc = payload.council && typeof payload.council === "object" ? payload.council : null;
  const rawCouncilSettings = (settings.council && typeof settings.council === "object")
    ? settings.council
    : (councilDoc && councilDoc.settings && typeof councilDoc.settings === "object" ? councilDoc.settings : null);
  const councilSettings = {
    enabled: rawCouncilSettings?.enabled === true,
    selectionMode: rawCouncilSettings?.selectionMode === "manual" ? "manual" : "auto",
    seatCount: rawCouncilSettings?.seatCount === 5 ? 5 : 3,
    trigger: rawCouncilSettings?.trigger === "after_rework" ? "after_rework" : "immediate",
    passRule: rawCouncilSettings?.passRule === "unanimous" ? "unanimous" : "majority",
    seats: Array.isArray(rawCouncilSettings?.seats)
      ? rawCouncilSettings.seats.filter(id => typeof id === "string" && id.trim()).map(id => id.trim())
      : [],
  };
  const models = (Array.isArray(payload.models) ? payload.models : [])
    .map(model => model && typeof model === "object" && typeof model.id === "string" && model.id.trim()
      ? {
        id: model.id.trim(),
        eligible: model.eligible === true,
        reason: typeof model.reason === "string" ? model.reason : "",
        displayName: typeof model.displayName === "string" ? model.displayName : "",
        pool: typeof model.pool === "string" ? model.pool : "",
        channel: typeof model.channel === "string" ? model.channel : "",
        host: typeof model.host === "string" ? model.host : "",
        hostName: typeof model.hostName === "string" ? model.hostName : "",
        modelSource: typeof model.modelSource === "string" ? model.modelSource : "",
      }
      : null)
    .filter(Boolean);
  const catalog = payload.catalog && typeof payload.catalog === "object" ? payload.catalog : {};
  const fallback = payload.fallback && typeof payload.fallback === "object" ? payload.fallback : {};
  return {
    settings: { mode, model, ...(settings.council ? { council: councilSettings } : {}) },
    council: councilDoc ? {
      settings: councilSettings,
      preselected: Array.isArray(councilDoc.preselected) ? councilDoc.preselected : [],
      backups: Array.isArray(councilDoc.backups) ? councilDoc.backups : [],
      effectiveSeats: Array.isArray(councilDoc.effectiveSeats) ? councilDoc.effectiveSeats : [],
      candidates: Array.isArray(councilDoc.candidates) ? councilDoc.candidates : [],
      pools: councilDoc.pools && typeof councilDoc.pools === "object" ? councilDoc.pools : { hasCustomPool: false, customEligible: 0, localEligible: 0 },
      fallbackApplied: councilDoc.fallbackApplied === true,
      fallbackReason: typeof councilDoc.fallbackReason === "string" ? councilDoc.fallbackReason : "",
    } : null,
    models,
    catalog: {
      source: typeof catalog.source === "string" ? catalog.source : "unavailable",
      updatedAt: typeof catalog.updatedAt === "string" ? catalog.updatedAt : "",
      error: typeof catalog.error === "string" ? catalog.error : "",
    },
    fallback: { enabled: fallback.enabled === true },
  };
}

function reviewMode() {
  return el("review-mode-manual").checked ? "manual" : "auto";
}

function reviewSelectedModel() {
  const custom = el("review-custom-model").value.trim();
  if (custom) return custom;
  return el("review-model").value.trim();
}

function setReviewStatus(message, tone = "neutral") {
  const status = el("review-settings-status");
  status.textContent = message;
  status.dataset.tone = tone;
  status.hidden = !message;
}

function hostNativeShortTag(modelOrId) {
  const host = typeof modelOrId === "object" && modelOrId ? String(modelOrId.host || "").trim().toLowerCase() : "";
  const explicitLabel = typeof modelOrId === "object" && modelOrId ? (modelOrId.hostShortLabel || "") : "";
  if (explicitLabel) return explicitLabel;
  const raw = typeof modelOrId === "object" && modelOrId ? String(modelOrId.id || "") : String(modelOrId || "");
  if (host === "workbuddy" || raw.startsWith("host-native/workbuddy/")) return "WorkBuddy 本地";
  if (host === "codex" || raw.startsWith("host-native/codex/")) return "Codex 本地";
  if (host === "pi" || raw.startsWith("host-native/pi/")) return "Pi 本地";
  if (host === "claude-code" || raw.startsWith("host-native/claude-code/")) return "Claude Code 本地";
  return "宿主原生 · Antigravity";
}

function reviewModelPoolTag(modelOrId) {
  const modelId = typeof modelOrId === "object" && modelOrId ? modelOrId.id : modelOrId;
  const channel = typeof modelOrId === "object" && modelOrId ? modelOrId.channel : "";
  const explicitPool = typeof modelOrId === "object" && modelOrId ? modelOrId.pool : "";
  if (channel === "host-native" || String(modelId || "").startsWith("host-native/")) {
    return hostNativeShortTag(modelOrId);
  }
  if (explicitPool === "custom") return "自定义 API 池";
  const doc = state.reviewCouncil;
  if (doc) {
    const cand = (doc.candidates || []).find(item => item && item.id === modelId);
    if (cand) {
      if (cand.channel === "host-native") return hostNativeShortTag(cand);
      if (cand.pool) return councilPoolLabel(cand.pool);
    }
  }
  if (!doc && !explicitPool) return "";
  return String(modelId || "").includes("::") ? "自定义 API 池" : "本地模型池";
}

function renderReviewModels(models) {
  const ordered = [...models].sort((a, b) => {
    const an = (a.channel === "host-native" || String(a.id).startsWith("host-native/")) ? 0 : 1;
    const bn = (b.channel === "host-native" || String(b.id).startsWith("host-native/")) ? 0 : 1;
    return an - bn;
  });
  const select = el("review-model");
  const placeholder = node("option", reviewMode() === "manual" ? "从目录选择模型" : "自动模式下不可选（切换到「手动」后选择）");
  placeholder.value = "";
  select.replaceChildren(placeholder, ...ordered.map(model => {
    const poolTag = reviewModelPoolTag(model);
    const titleText = model.displayName ? `${model.displayName}（${model.id}）` : model.id;
    const labelText = titleText + (poolTag ? " · " + poolTag : "") + (model.eligible ? "" : " · 不适合");
    const option = node("option", labelText);
    option.value = model.id;
    return option;
  }));

  const rows = ordered.map(model => {
    const row = node("li", undefined, "review-model-item");
    const identity = node("div", undefined, "review-model-identity");
    const titleText = model.displayName ? `${model.displayName}（${model.id}）` : model.id;
    identity.append(node("strong", titleText, "identifier"));
    const poolTag = reviewModelPoolTag(model);
    if (poolTag) identity.append(node("span", poolTag, "review-council-pool-tag"));
    const state = node("span", model.eligible ? "可作最终审查" : "不适合最终审查", "review-model-state");
    state.dataset.tone = model.eligible ? "positive" : "warning";
    identity.append(state);
    row.append(identity);
    if (model.reason) row.append(node("p", model.reason, "review-model-reason"));
    return row;
  });
  showCollection("review-model-list", "review-models-empty", rows, "当前模型目录为空。");
}

function renderReviewCatalog(catalog) {
  const status = el("review-catalog-status");
  const parts = ["目录 " + (Object.hasOwn(reviewCatalogNames, catalog.source)
    ? reviewCatalogNames[catalog.source] : display(catalog.source))];
  const updated = dateLabel(catalog.updatedAt);
  if (updated !== dash) parts.push("更新于 " + updated);
  status.textContent = parts.join(" · ");

  const error = el("review-catalog-error");
  error.textContent = catalog.error || "";
  error.dataset.tone = "negative";
  error.hidden = !catalog.error;
}

function updateReviewModelWarning() {
  const warning = el("review-model-warning");
  const model = reviewSelectedModel();
  if (reviewMode() !== "manual" || !model) {
    warning.hidden = true;
    warning.textContent = "";
    return;
  }
  const record = state.reviewModels.find(item => item.id === model);
  const fallbackText = state.reviewFallback.enabled === true
    ? "执行时若失联，将按已开启的 fallback 自动选择合格审查候选。"
    : "接口尚未确认 fallback 是否开启。";
  warning.textContent = record
    ? (record.eligible
      ? "目录标记该模型可作最终审查。" + fallbackText
      : "目录标记该模型不适合最终审查" + (record.reason ? "：" + record.reason : "。") + fallbackText)
    : "当前目录未列出 " + model + "；仍可保存该模型 ID。" + fallbackText;
  warning.dataset.tone = record && record.eligible ? "neutral" : "warning";
  warning.hidden = false;
}

function syncReviewModelControls() {
  const manual = reviewMode() === "manual";
  const select = el("review-model");
  select.disabled = !manual;
  const firstOption = select.children && select.children[0];
  if (firstOption && firstOption.value === "") {
    firstOption.textContent = manual ? "从目录选择模型" : "自动模式下不可选（切换到「手动」后选择）";
  }
  el("review-custom-model").disabled = !manual;
}

function councilPoolLabel(pool) {
  return pool === "custom" ? "自定义 API 池" : "本地模型池";
}

function councilFamilyKey(modelId) {
  let raw = String(modelId || "").trim().toLowerCase();
  const sep = raw.indexOf("::");
  if (sep >= 0) raw = raw.slice(sep + 2);
  const tag = raw.indexOf("@");
  if (tag >= 0) raw = raw.slice(0, tag);
  return raw;
}

function computeCouncilPreview(seatCount) {
  const doc = state.reviewCouncil;
  if (!doc) return [];
  const ranked = [...(doc.preselected || []), ...(doc.backups || [])]
    .filter(item => item && item.id);
  if (ranked.length >= seatCount || (ranked.length && !(doc.candidates || []).length)) {
    return ranked.slice(0, seatCount);
  }
  const eligible = (doc.candidates || []).filter(item => item && item.eligible === true && item.id);
  const customList = eligible.filter(item => item.pool === "custom");
  const localList = eligible.filter(item => item.pool !== "custom");
  const ordered = [];
  const used = new Set();
  for (const item of ranked) {
    if (!used.has(item.id)) {
      used.add(item.id);
      ordered.push(item);
    }
  }
  for (const distinct of [true, false]) {
    const usedFamilies = new Set(ordered.map(item => councilFamilyKey(item.id)));
    let ci = 0;
    let li = 0;
    const primary = customList.length ? customList : localList;
    const secondary = customList.length ? localList : [];
    while (ci < primary.length || li < secondary.length) {
      let progressed = false;
      for (const [list, isPrimary] of [[primary, true], [secondary, false]]) {
        let idx = isPrimary ? ci : li;
        while (idx < list.length) {
          const item = list[idx];
          idx += 1;
          if (isPrimary) ci = idx; else li = idx;
          const fam = councilFamilyKey(item.id);
          if (used.has(item.id) || (distinct && usedFamilies.has(fam))) continue;
          used.add(item.id);
          usedFamilies.add(fam);
          ordered.push(item);
          progressed = true;
          break;
        }
      }
      if (!progressed) break;
    }
  }
  return ordered.slice(0, seatCount);
}

function currentCouncilForm() {
  const enabled = el("review-council-enabled").checked === true;
  let selectionMode = "auto";
  let seatCount = 3;
  if (el("review-council-selection-manual").checked) selectionMode = "manual";
  else if (el("review-council-selection-auto5").checked) seatCount = 5;
  const trigger = el("review-council-trigger-after").checked ? "after_rework" : "immediate";
  const passRule = el("review-council-rule-unanimous").checked ? "unanimous" : "majority";
  return {
    enabled,
    selectionMode,
    seatCount,
    trigger,
    passRule,
    seats: selectionMode === "manual" ? [...state.reviewCouncilManualSeats] : [],
  };
}

function renderCouncilControls({ preserve = false } = {}) {
  const doc = state.reviewCouncil;
  const cfg = preserve ? currentCouncilForm() : (doc?.settings || {
    enabled: false, selectionMode: "auto", seatCount: 3, trigger: "immediate", passRule: "majority", seats: [],
  });
  if (!preserve) {
    state.reviewCouncilManualSeats = Array.isArray(cfg.seats) ? [...cfg.seats] : [];
  }
  el("review-council-enabled").checked = cfg.enabled === true;
  el("review-council-selection-auto3").checked = cfg.selectionMode !== "manual" && cfg.seatCount !== 5;
  el("review-council-selection-auto5").checked = cfg.selectionMode !== "manual" && cfg.seatCount === 5;
  el("review-council-selection-manual").checked = cfg.selectionMode === "manual";
  el("review-council-trigger-immediate").checked = cfg.trigger !== "after_rework";
  el("review-council-trigger-after").checked = cfg.trigger === "after_rework";
  el("review-council-rule-majority").checked = cfg.passRule !== "unanimous";
  el("review-council-rule-unanimous").checked = cfg.passRule === "unanimous";

  const configBox = el("review-council-config");
  configBox.dataset.disabled = cfg.enabled ? "false" : "true";
  for (const id of [
    "review-council-selection-auto3", "review-council-selection-auto5", "review-council-selection-manual",
    "review-council-trigger-immediate", "review-council-trigger-after",
    "review-council-rule-majority", "review-council-rule-unanimous", "review-council-fill-auto",
  ]) {
    el(id).disabled = !cfg.enabled;
  }

  const pools = doc?.pools || { hasCustomPool: false, customEligible: 0, localEligible: 0 };
  const summaryParts = [
    pools.hasCustomPool
      ? "自定义 API 池 " + pools.customEligible + " 个合格 · 本地模型池 " + pools.localEligible + " 个合格"
      : "未启用自定义 API 模型池 · 默认仅从本地模型池（" + pools.localEligible + " 个合格）预选",
    cfg.enabled ? "已开启议会复审" : "当前开关关闭（按现有单审查员流程执行）",
  ];
  el("review-council-pool-summary").textContent = summaryParts.join(" · ");

  const candidates = (doc?.candidates || []).filter(item => item && item.eligible === true);
  const candidateMap = new Map(candidates.map(item => [item.id, item]));
  const previewSeats = cfg.selectionMode === "manual"
    ? state.reviewCouncilManualSeats.map(id => candidateMap.get(id) || { id, pool: id.includes("::") ? "custom" : "local" })
    : computeCouncilPreview(cfg.seatCount);

  const previewRows = previewSeats.map((seat, idx) => {
    const li = node("li", undefined, "review-council-chip");
    li.append(
      node("span", (idx + 1) + ". " + seat.id, "identifier"),
      node("span", councilPoolLabel(seat.pool), "review-council-pool-tag"),
    );
    return li;
  });
  showCollection(
    "review-council-seats-preview",
    "review-council-seats-empty",
    previewRows,
    cfg.selectionMode === "manual" ? "请从下方勾选 1–5 个模型作为固定议员。" : "暂无满足审查条件的议会候选模型。",
  );

  const manualMode = cfg.selectionMode === "manual";
  el("review-council-manual-box").hidden = !manualMode;
  el("review-council-fill-auto").hidden = !manualMode;
  const selectedSet = new Set(state.reviewCouncilManualSeats);
  const manualCandidates = [...candidates];
  for (const savedId of state.reviewCouncilManualSeats) {
    if (!candidateMap.has(savedId)) {
      manualCandidates.unshift({
        id: savedId,
        pool: savedId.includes("::") ? "custom" : "local",
        staleMissing: true,
      });
    }
  }
  const checkRows = manualCandidates.map(cand => {
    const item = node("li", undefined, "review-council-check-item");
    const labelEl = node("label");
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.value = cand.id;
    checkbox.checked = selectedSet.has(cand.id);
    checkbox.disabled = !cfg.enabled || (!checkbox.checked && selectedSet.size >= 5);
    checkbox.addEventListener("change", () => {
      state.reviewDirty = true;
      state.reviewCouncilDirty = true;
      if (checkbox.checked) {
        if (!state.reviewCouncilManualSeats.includes(cand.id) && state.reviewCouncilManualSeats.length < 5) {
          state.reviewCouncilManualSeats.push(cand.id);
        }
      } else {
        state.reviewCouncilManualSeats = state.reviewCouncilManualSeats.filter(id => id !== cand.id);
      }
      renderCouncilControls({ preserve: true });
    });
    labelEl.append(
      checkbox,
      node("span", cand.id, "identifier"),
      node("span", cand.staleMissing ? "当前目录未列出（取消勾选可移除）" : councilPoolLabel(cand.pool), "review-council-pool-tag"),
    );
    item.append(labelEl);
    return item;
  });
  el("review-council-seat-list").replaceChildren(...checkRows);
  el("review-council-manual-note").textContent = manualMode
    ? "已选 " + state.reviewCouncilManualSeats.length + "/5 名固定议员；运行时会优先挑选其他健康席位并自动避开原否决模型。"
    : "";
}

function renderReviewSettings(payload, { preserveForm = false, statusMessage = "", statusTone = "neutral" } = {}) {
  const normalized = normalizeReviewSettings(payload);
  if (!normalized) {
    setReviewStatus("审查设置接口返回结构无效。", "negative");
    return false;
  }
  state.reviewSettings = normalized.settings;
  state.reviewModels = normalized.models;
  state.reviewCatalog = normalized.catalog;
  state.reviewFallback = normalized.fallback;
  state.reviewCouncil = normalized.council;
  if (!preserveForm) {
    state.reviewCouncilHasSaved = Boolean(normalized.settings.council);
    state.reviewCouncilDirty = false;
  }
  const preserve = preserveForm;
  const mode = preserve ? reviewMode() : normalized.settings.mode;
  const model = preserve ? reviewSelectedModel() : normalized.settings.model || "";
  state.reviewLoaded = true;
  el("review-mode-auto").checked = mode === "auto";
  el("review-mode-manual").checked = mode === "manual";
  renderReviewModels(normalized.models);
  const listed = normalized.models.some(item => item.id === model);
  el("review-custom-model").value = model && !listed ? model : "";
  el("review-model").value = listed ? model : "";
  syncReviewModelControls();
  renderReviewCatalog(normalized.catalog);
  const fallback = el("review-fallback-status");
  fallback.textContent = normalized.fallback.enabled
    ? "失联自动选择已开启：手动模型不可用时，运行时改选合格审查候选。"
    : "接口未报告 fallback 开启。";
  updateReviewModelWarning();
  renderCouncilControls({ preserve: preserve && state.reviewCouncilDirty });
  if (!preserve) state.reviewDirty = false;
  setReviewStatus(statusMessage, statusTone);
  return true;
}
function showReviewLoadFailure(message) {
  state.reviewLoaded = false;
  el("review-mode-auto").checked = true;
  el("review-mode-manual").checked = false;
  el("review-custom-model").value = "";
  el("review-model").value = "";
  syncReviewModelControls();
  el("review-fallback-status").textContent = "等待接口确认 fallback 状态。";
  el("review-catalog-status").textContent = "模型目录未读取。";
  el("review-catalog-error").hidden = true;
  showCollection("review-model-list", "review-models-empty", [], "无法读取模型目录。");
  updateReviewModelWarning();
  setReviewStatus(message, "negative");
}

function setReviewBusy(busy) {
  state.reviewBusy = busy;
  el("review-save").disabled = Boolean(busy);
  el("review-models-refresh").disabled = Boolean(busy);
  el("review-save").textContent = busy === "save" ? "保存中" : "保存审查设置";
  el("review-models-refresh").textContent = busy === "refresh" ? "刷新中" : "刷新模型目录";
}

async function loadReviewSettings() {
  if (!state.ready || state.reviewBusy) return;
  setReviewBusy("load");
  setReviewStatus("正在读取审查设置。", "neutral");
  try {
    const response = await fetch("/api/review-settings", {
      cache: "no-store",
      signal: AbortSignal.timeout(6000),
    });
    const payload = await responsePayload(response);
    if (!response.ok) throw new Error(responseMessage(payload, "审查设置读取失败。"));
    if (!renderReviewSettings(payload, { statusMessage: "审查设置已读取。", statusTone: "neutral" })) {
      throw new Error("审查设置接口返回结构无效。");
    }
  } catch (error) {
    showReviewLoadFailure(error?.message || "审查设置读取失败，请稍后重试。");
  } finally {
    setReviewBusy("");
  }
}

async function reviewMutation(path, body, timeoutMs = 10000) {
  const token = await managementAccess();
  if (!token) throw new Error("无法取得本机管理令牌。");
  const options = {
    method: "POST",
    headers: { "X-Coding-Hub-Token": token },
    signal: AbortSignal.timeout(timeoutMs),
  };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const payload = await responsePayload(response);
  if (!response.ok) {
    if (response.status === 401 || response.status === 403) {
      if (!el("component-token").value.trim() && state.managementToken === token) state.managementToken = "";
      throw new Error("管理令牌无效或已过期。");
    }
    throw new Error(responseMessage(payload, "审查设置操作未完成。"));
  }
  return payload;
}

async function saveReviewSettings(event) {
  event.preventDefault();
  if (!state.ready || state.reviewBusy) return;
  const mode = reviewMode();
  const model = mode === "manual" ? reviewSelectedModel() : null;
  if (mode === "manual" && !model) {
    setReviewStatus("手动模式需要选择或填写模型 ID。", "negative");
    el("review-model").focus();
    return;
  }
  const councilPayload = (state.reviewCouncilHasSaved || state.reviewCouncilDirty || el("review-council-enabled").checked)
    ? currentCouncilForm()
    : null;
  if (councilPayload && councilPayload.enabled && councilPayload.selectionMode === "manual" && !councilPayload.seats.length) {
    setReviewStatus("手动勾选议员模式下启用议会复审时，至少需选择 1 个模型。", "negative");
    return;
  }
  const requestBody = councilPayload ? { mode, model, council: councilPayload } : { mode, model };
  setReviewBusy("save");
  setReviewStatus("正在保存审查设置。", "neutral");
  try {
    const payload = await reviewMutation("/api/review-settings", requestBody);
    if (!renderReviewSettings(payload, { statusMessage: "审查设置已保存；对新创建的团队生效。", statusTone: "positive" })) {
      throw new Error("审查设置接口返回结构无效。");
    }
  } catch (error) {
    setReviewStatus(error?.message || "审查设置保存失败，当前编辑已保留。", "negative");
  } finally {
    setReviewBusy("");
  }
}

async function refreshReviewModels() {
  if (!state.ready || state.reviewBusy) return;
  setReviewBusy("refresh");
  setReviewStatus("正在刷新模型目录；不会执行生成探针。", "neutral");
  try {
    const payload = await reviewMutation("/api/review-models/refresh");
    const normalized = normalizeReviewSettings(payload);
    if (!normalized) throw new Error("审查设置接口返回结构无效。");
    const failed = Boolean(normalized.catalog.error);
    renderReviewSettings(payload, {
      preserveForm: state.reviewDirty,
      statusMessage: failed
        ? "模型目录刷新失败：" + normalized.catalog.error + " 已保留当前目录。"
        : "模型目录已刷新。",
      statusTone: failed ? "negative" : "positive",
    });
  } catch (error) {
    setReviewStatus(error?.message || "模型目录刷新失败；当前目录与编辑已保留。", "negative");
  } finally {
    setReviewBusy("");
  }
}

function normalizeMuseBrowser(payload) {
  if (!payload || typeof payload !== "object") return null;
  const settings = payload.settings && typeof payload.settings === "object" ? payload.settings : {};
  const status = payload.status && typeof payload.status === "object" ? payload.status : {};
  const bridge = payload.bridge && typeof payload.bridge === "object" ? payload.bridge : {};
  const port = Number(settings.port);
  const browser = ["default", "chrome", "edge"].includes(settings.browser) ? settings.browser : "default";
  return {
    settings: { port: Number.isSafeInteger(port) && port >= 1024 && port <= 65535 ? port : null, browser },
    status: {
      state: typeof status.state === "string" ? status.state : "",
      browserRunning: status.browserRunning === true ? true : status.browserRunning === false ? false : null,
      loggedIn: status.loggedIn === true ? true : status.loggedIn === false ? false : null,
      composerReady: status.composerReady === true ? true : status.composerReady === false ? false : null,
      message: typeof status.message === "string" ? status.message : "",
    },
    bridge: {
      configuredPort: Number.isSafeInteger(Number(bridge.configuredPort)) ? Number(bridge.configuredPort) : null,
      routedPort: Number.isSafeInteger(Number(bridge.routedPort)) ? Number(bridge.routedPort) : null,
      portApplied: bridge.portApplied === true ? true : bridge.portApplied === false ? false : null,
    },
  };
}

function museStage(value, labels) {
  const [trueText, falseText, unknownText] = labels;
  const stage = node("span", value === true ? trueText : value === false ? falseText : unknownText, "muse-stage");
  stage.dataset.tone = value === true ? "positive" : value === false ? "warning" : "neutral";
  return stage;
}

function setMuseFeedback(message, tone = "neutral") {
  const feedback = el("muse-browser-feedback");
  feedback.textContent = message;
  feedback.dataset.tone = tone;
  feedback.hidden = !message;
}

function setMuseBusy(busy) {
  state.museBrowserBusy = busy;
  el("muse-browser-save").disabled = Boolean(busy);
  el("muse-browser-refresh").disabled = Boolean(busy);
  el("muse-browser-wake").disabled = Boolean(busy);
  el("muse-browser-save").textContent = busy === "save" ? "保存中" : "保存端口与浏览器";
  el("muse-browser-refresh").textContent = busy === "refresh" ? "刷新中" : "刷新连接状态";
  el("muse-browser-wake").textContent = busy === "wake" ? "唤醒中" : "唤醒浏览器";
}

function renderMuseBrowser(payload, { preserveForm = false, statusMessage = "", statusTone = "neutral" } = {}) {
  const normalized = normalizeMuseBrowser(payload);
  if (!normalized) {
    setMuseFeedback("Muse 浏览器接口返回结构无效。", "negative");
    return false;
  }
  state.museBrowser = normalized;
  state.museBrowserLoaded = true;
  state.museBrowserLastCheck = Date.now();
  if (!preserveForm) {
    el("muse-browser-port").value = normalized.settings.port === null ? "" : String(normalized.settings.port);
    el("muse-browser-choice").value = normalized.settings.browser;
    state.museBrowserDirty = false;
  }

  const cdp = el("muse-browser-cdp");
  cdp.replaceChildren(museStage(normalized.status.browserRunning, ["已连接", "未运行", "状态未知"]));
  const login = el("muse-login");
  login.replaceChildren(museStage(normalized.status.loggedIn, ["已登录", "未登录", "状态未知"]));
  const composer = el("muse-composer");
  composer.replaceChildren(museStage(normalized.status.composerReady, ["可输入", "尚不可输入", "状态未知"]));
  el("muse-browser-message").textContent = normalized.status.message
    || (normalized.status.state ? "接口状态：" + normalized.status.state : "");

  const bridge = normalized.bridge;
  const parts = [];
  if (bridge.configuredPort !== null) parts.push("现有桌面 MCP 配置端口 " + bridge.configuredPort);
  if (bridge.routedPort !== null) parts.push("Hub 独立路由端口 " + bridge.routedPort);
  if (bridge.portApplied === true) parts.push("保存端口与现有桌面 MCP 配置一致");
  else if (bridge.portApplied === false) parts.push("保存端口与现有桌面 MCP 配置不同；现有桌面 MCP 需重载后才更新");
  else parts.push("端口一致性未返回");
  el("muse-bridge-status").textContent = parts.join(" · ")
    + "。已保存的端口用于 Coding Hub 独立连接；当前桌面连接沿用启动时的配置。";
  if (statusMessage !== null) setMuseFeedback(statusMessage, statusTone);
  return true;
}

function showMuseLoadFailure(message) {
  state.museBrowserLoaded = false;
  for (const id of ["muse-browser-cdp", "muse-login", "muse-composer"]) {
    el(id).replaceChildren(node("span", "读取失败", "muse-stage"));
  }
  el("muse-browser-message").textContent = message;
  el("muse-bridge-status").textContent = "端口与桥接信息未读取。";
  setMuseFeedback(message, "negative");
}

async function loadMuseBrowser({ preserveForm = false, quiet = false } = {}) {
  if (!state.ready || state.museBrowserBusy) return;
  state.museBrowserLastCheck = Date.now();
  setMuseBusy("refresh");
  if (!quiet) setMuseFeedback("正在读取 Muse 浏览器状态；本操作不会启动浏览器。", "neutral");
  try {
    const response = await fetch("/api/muse-browser", {
      cache: "no-store",
      signal: AbortSignal.timeout(16000),
    });
    const payload = await responsePayload(response);
    if (!response.ok) throw new Error(responseMessage(payload, "Muse 浏览器状态读取失败。"));
    if (!renderMuseBrowser(payload, {
      preserveForm,
      statusMessage: quiet ? null : "Muse 浏览器状态已读取；本操作不会启动浏览器。",
      statusTone: "neutral",
    })) throw new Error("Muse 浏览器接口返回结构无效。");
  } catch (error) {
    showMuseLoadFailure(error?.message || "Muse 浏览器状态读取失败。");
  } finally {
    setMuseBusy("");
  }
}

async function museMutation(path, body) {
  const token = await managementAccess();
  if (!token) throw new Error("无法取得本机管理令牌。");
  const options = {
    method: "POST",
    headers: { "X-Coding-Hub-Token": token },
    signal: AbortSignal.timeout(20000),
  };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const payload = await responsePayload(response);
  if (!response.ok) {
    if (response.status === 401 || response.status === 403) {
      if (!el("component-token").value.trim() && state.managementToken === token) state.managementToken = "";
      throw new Error("管理令牌无效或已过期。");
    }
    throw new Error(responseMessage(payload, "Muse 浏览器操作未完成。"));
  }
  return payload;
}

async function saveMuseBrowserSettings(event) {
  event.preventDefault();
  if (!state.ready || state.museBrowserBusy) return;
  const port = Number(el("muse-browser-port").value);
  const browser = el("muse-browser-choice").value;
  if (!Number.isSafeInteger(port) || port < 1024 || port > 65535) {
    setMuseFeedback("CDP 端口必须是 1024–65535 的整数。", "negative");
    el("muse-browser-port").focus();
    return;
  }
  if (!["default", "chrome", "edge"].includes(browser)) {
    setMuseFeedback("请选择系统默认、Chrome 或 Edge。", "negative");
    return;
  }
  setMuseBusy("save");
  setMuseFeedback("正在保存 Muse 浏览器设置。", "neutral");
  try {
    const payload = await museMutation("/api/muse-browser/settings", { port, browser });
    if (!renderMuseBrowser(payload, { statusMessage: "Muse 浏览器设置已保存。", statusTone: "positive" })) {
      throw new Error("Muse 浏览器接口返回结构无效。");
    }
  } catch (error) {
    setMuseFeedback(error?.message || "Muse 浏览器设置保存失败，当前编辑已保留。", "negative");
  } finally {
    setMuseBusy("");
  }
}

async function wakeMuseBrowser() {
  if (!state.ready || state.museBrowserBusy) return;
  setMuseBusy("wake");
  setMuseFeedback("正在按已保存设置唤醒浏览器。", "neutral");
  try {
    const payload = await museMutation("/api/muse-browser/wake");
    if (!renderMuseBrowser(payload, {
      preserveForm: state.museBrowserDirty,
      statusMessage: "唤醒请求已完成，以下为接口返回状态。",
      statusTone: "neutral",
    })) throw new Error("Muse 浏览器接口返回结构无效。");
    if (state.museBrowser?.status?.state === "starting") {
      setTimeout(() => {
        if (location.hash === "#muse-browser" && !state.museBrowserBusy) {
          loadMuseBrowser({ preserveForm: state.museBrowserDirty, quiet: true });
        }
      }, 2500);
    }
  } catch (error) {
    setMuseFeedback(error?.message || "唤醒请求失败；不会自动重试或启动浏览器。", "negative");
  } finally {
    setMuseBusy("");
  }
}

async function loadUpstreamComponents(options = {}) {
  if (!state.ready) return;
  if (options.showLoading) el("upstream-components-empty").textContent = "正在读取第三方上游组件。";
  try {
    const response = await fetch("/api/components", {
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
    });
    const payload = await responsePayload(response);
    if (!response.ok) throw new Error(responseMessage(payload, "组件目录读取失败。"));
    state.upstreamComponents = componentList(payload);
    state.upstreamLoaded = true;
    renderUpstreamComponents(state.upstreamComponents.length ? "" : "尚未登记第三方上游组件。");
  } catch (error) {
    if (!state.upstreamLoaded) {
      state.upstreamComponents = [];
      renderUpstreamComponents("无法读取第三方上游组件。请确认控制台后端已启用组件接口。");
    }
    if (options.reportError) {
      componentFeedback(error?.message || "无法读取第三方上游组件。", "negative");
    }
  }
}

function managementToken() {
  const input = el("component-token");
  return input.value.trim() || state.managementToken;
}

async function managementAccess() {
  const existing = managementToken();
  if (existing) return existing;
  if (state.tokenRequest) return state.tokenRequest;
  state.tokenRequest = (async () => {
    try {
      const response = await fetch("/api/bootstrap", { cache: "no-store", signal: AbortSignal.timeout(6000) });
      if (!response.ok) throw new Error("bootstrap failed");
      const payload = await response.json();
      if (typeof payload.token !== "string" || !payload.token.trim()) throw new Error("missing token");
      state.managementToken = payload.token;
      return payload.token;
    } catch {
      componentFeedback("无法连接本机组件管理服务。请确认控制台已启动后重试。", "negative");
      return "";
    } finally {
      state.tokenRequest = null;
    }
  })();
  return state.tokenRequest;
}

async function componentRequest(path, body) {
  const token = await managementAccess();
  if (!token) return null;
  const response = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Coding-Hub-Token": token,
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(120000),
  });
  const payload = await responsePayload(response);
  if (!response.ok) {
    if (response.status === 401 || response.status === 403) {
      if (!el("component-token").value.trim() && state.managementToken === token) state.managementToken = "";
      throw new Error("管理令牌无效或已过期。");
    }
    throw new Error(responseMessage(payload, "组件操作未完成。"));
  }
  return payload;
}

function mergeComponentResult(payload, fallback) {
  const candidate = payload?.component && typeof payload.component === "object"
    ? payload.component
    : payload && typeof payload === "object" && typeof payload.id === "string"
      ? payload
      : null;
  if (!candidate) return null;
  const normalized = normalizedComponent({ ...fallback, ...candidate });
  if (!normalized) return null;
  const index = state.upstreamComponents.findIndex(item => item.id === normalized.id);
  if (index >= 0) state.upstreamComponents[index] = normalized;
  return normalized;
}

const componentOperations = {
  check: {
    path: "/api/components/check",
    label: "检查中",
    success: "已提交更新检查。",
    body: component => ({ id: component.id }),
  },
  update: {
    path: "/api/components/update",
    label: "更新中",
    success: "组件更新已完成。",
    body: (component, options = {}) => ({
      id: component.id,
      commit: component.latestCommit,
      version: component.latestVersion,
      allowLicenseChange: options.allowLicenseChange === true,
    }),
  },
  ignore: {
    path: "/api/components/ignore",
    label: "忽略中",
    success: "已忽略该版本。",
    body: component => ({
      id: component.id,
      commit: component.latestCommit,
      version: component.latestVersion,
    }),
  },
  rollback: {
    path: "/api/components/rollback",
    label: "回退中",
    success: "组件已回退。",
    body: component => ({ id: component.id }),
  },
};

async function runComponentOperation(button, action) {
  if (state.componentBusy) return;
  const component = state.upstreamComponents.find(item => item.id === button.dataset.componentId);
  if (!component || !Object.hasOwn(componentOperations, action)) return;
  const operation = componentOperations[action];
  if (action === "ignore" && !component.latestVersion && !component.latestCommit) {
    componentFeedback("当前没有可忽略的目标版本。", "negative");
    return;
  }
  if (!managementToken() && !await managementAccess()) return;
  if (state.componentBusy) return;

  state.componentBusy = action + ":" + component.id;
  el("component-feedback").hidden = true;
  button.disabled = true;
  button.textContent = operation.label;
  const knownUpdate = {
    latestVersion: component.latestVersion,
    latestCommit: component.latestCommit,
    releaseNotesUrl: component.releaseUrl,
    releaseNotes: component.releaseNotes,
    diff: component.diffs,
    adaptationImpact: component.adaptationImpact,
    licenseChanged: action === "update" ? false : component.licenseChanged,
    licenseImpact: component.licenseImpact,
  };
  try {
    let payload;
    if (action === "update") {
      const result = await CodingHubComponentUpdate.guardedUpdate(component, {
        confirmUpdate: window.confirm,
        send: requestPayload => componentRequest(operation.path, requestPayload),
      });
      if (!result.requested) {
        componentFeedback(result.message, "neutral");
        return;
      }
      payload = result.response;
    } else {
      payload = await componentRequest(operation.path, operation.body(component));
    }
    if (payload === null) return;
    componentFeedback(responseMessage(payload, operation.success), "positive");
    await loadUpstreamComponents();
    const current = state.upstreamComponents.find(item => item.id === component.id);
    mergeComponentResult(payload, { ...current, ...knownUpdate });
  } catch (error) {
    componentFeedback(error?.message || "组件操作失败，请稍后重试。", "negative");
  } finally {
    state.componentBusy = "";
    renderUpstreamComponents();
  }
}

async function changeComponentPolicy(select) {
  if (state.componentBusy) return;
  const component = state.upstreamComponents.find(item => item.id === select.dataset.componentPolicy);
  const policy = select.value;
  if (!component || !["manual", "auto", "ignored"].includes(policy)) return;
  if (!managementToken() && !await managementAccess()) {
    select.value = component.policy;
    return;
  }
  if (state.componentBusy) return;

  state.componentBusy = "policy:" + component.id;
  el("component-feedback").hidden = true;
  select.disabled = true;
  try {
    const payload = await componentRequest("/api/components/policy", { id: component.id, policy });
    if (payload === null) return;
    component.policy = policy;
    componentFeedback(responseMessage(payload, "更新策略已保存。"), "positive");
    await loadUpstreamComponents();
  } catch (error) {
    select.value = component.policy;
    componentFeedback(error?.message || "更新策略保存失败，请稍后重试。", "negative");
  } finally {
    state.componentBusy = "";
    renderUpstreamComponents();
  }
}

function showConnection(connected) {
  const indicator = el("connection");
  const status = connected ? "快照已连接" : "快照连接中断";
  indicator.dataset.state = connected ? "live" : "offline";
  if (indicator.textContent !== status) indicator.textContent = status;
  const notice = el("sync-notice");
  const updated = el("updated-at");
  if (state.lastGoodAt) updated.textContent = "自动同步 · " + dateLabel(state.lastGoodAt, timeFormat);
  else updated.textContent = "尚无快照";

  notice.hidden = connected;
  if (!connected) {
    const message = state.lastGoodAt
      ? "快照更新失败，当前显示上次成功读取的数据。"
      : "无法读取运行快照。可手动刷新，控制台也会自动重试。";
    if (notice.textContent !== message) notice.textContent = message;
  }
}

async function getSnapshot({ fresh = false } = {}) {
  try {
    const endpoint = fresh ? "/api/snapshot?fresh=1" : "/api/snapshot";
    const response = await fetch(endpoint, {
      cache: "no-store",
      signal: AbortSignal.timeout(6000),
    });
    if (!response.ok) throw new Error("Snapshot fetch failed");
    const data = await response.json();
    if (!data || !data.counts || !Array.isArray(data.agents) || !Array.isArray(data.projects)) {
      throw new Error("Snapshot response shape is invalid");
    }

    const { generatedAt, ...content } = data;
    const fingerprint = JSON.stringify(content);
    state.snapshot = data;
    if (fingerprint !== state.renderedData) {
      renderSnapshot(data);
      state.renderedData = fingerprint;
    }
    state.lastGoodAt = generatedAt || new Date();
    showConnection(true);
  } catch {
    showConnection(false);
    if (!state.lastGoodAt) {
      for (const id of ["recent-empty", "coverage-empty", "agents-empty", "projects-empty", "components-empty"]) {
        el(id).textContent = "等待首份可用快照。";
      }
    }
  }
}

function pollMuseBrowser() {
  if (location.hash !== "#muse-browser" || document.hidden || state.museBrowserBusy
      || Date.now() - state.museBrowserLastCheck < 15000) return;
  state.museBrowserLastCheck = Date.now();
  loadMuseBrowser({ preserveForm: state.museBrowserDirty, quiet: true });
}

function refresh(options = {}) {
  if (!state.ready) return;
  clearTimeout(state.timer);
  const fresh = Boolean(options && (options.fresh === true || "type" in options));
  if (state.poll) {
    if (fresh) state.pendingFresh = true;
    return state.poll;
  }
  if (fresh) state.lastFocusRefreshAt = Date.now();
  pollMuseBrowser();
  state.poll = getSnapshot({ fresh }).finally(() => {
    state.poll = null;
    if (state.pendingFresh) {
      state.pendingFresh = false;
      refresh({ fresh: true });
      return;
    }
    state.timer = setTimeout(() => refresh({ fresh: false }), document.hidden ? 5000 : 1000);
  });
  return state.poll;
}

function showFeedback(message, tone) {
  const feedback = el("project-feedback");
  feedback.dataset.tone = tone;
  feedback.textContent = message;
  feedback.hidden = false;
}

async function registerProject(event) {
  event.preventDefault();
  if (!state.ready) return;
  const input = el("project-path");
  const button = el("register-project");
  const path = input.value.trim();
  if (!path) {
    showFeedback("请输入项目的绝对路径。", "negative");
    input.focus();
    return;
  }
  if (button.disabled) return;
  button.disabled = true;
  button.textContent = "登记中";
  el("project-feedback").hidden = true;

  try {
    const bootstrap = await fetch("/api/bootstrap", {
      cache: "no-store",
      signal: AbortSignal.timeout(6000),
    });
    if (!bootstrap.ok) throw new Error("Registration bootstrap failed");
    const { token } = await bootstrap.json();
    if (typeof token !== "string" || !token) throw new Error("Registration token unavailable");

    const response = await fetch("/api/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Coding-Hub-Token": token },
      body: JSON.stringify({ path }),
      signal: AbortSignal.timeout(6000),
    });

    if (response.status === 400) {
      showFeedback("项目登记未完成，请检查路径是否为本机已有目录。", "negative");
      return;
    }
    if (!response.ok) throw new Error("Registration failed");

    if (input.value.trim() === path) input.value = "";
    showFeedback("项目已登记。", "positive");
    if (state.poll) await state.poll;
    await refresh();
  } catch {
    showFeedback("无法确认登记结果。请刷新项目列表后重试。", "negative");
  } finally {
    button.disabled = false;
    button.textContent = "登记项目";
  }
}

function runtimeTarget(pointer, currentOrigin) {
  if (pointer?.schemaVersion !== 1 || pointer.protocolVersion !== 3
    || typeof pointer.startedAt !== "string" || !Number.isFinite(Date.parse(pointer.startedAt))) return null;
  const value = pointer.url;
  if (typeof value !== "string" || value !== value.trim()) return null;
  const port = /^http:\/\/127\.0\.0\.1:([1-9]\d{0,4})\/$/.exec(value)?.[1];
  if (!port || Number(port) > 65535) return null;
  const target = new URL(value);
  return target.origin === currentOrigin ? null : target;
}

async function resolveRuntime() {
  if (typeof window !== "undefined" && window.__CODING_HUB_SIDECAR_BRIDGE__) return false;
  try {
    const response = await fetch("/assets/runtime-location.json", {
      mode: "same-origin", credentials: "omit", redirect: "error", cache: "no-store",
      signal: AbortSignal.timeout(2000),
    });
    if (!response.ok) return false;
    const target = runtimeTarget(await response.json(), location.origin);
    if (!target || (document.referrer && target.origin === new URL(document.referrer).origin)) return false;
    const health = await fetch(target.origin + "/healthz", {
      mode: "no-cors", credentials: "omit", redirect: "error", referrerPolicy: "no-referrer", cache: "no-store",
      signal: AbortSignal.timeout(2000),
    });
    if (health.type !== "opaque" && !health.ok) return false;
    location.replace(target.href + location.hash);
    return true;
  } catch {
    return false;
  }
}

const customPoolNames = {
  auto: "自动（综合竞争）",
  custom: "自定义模型池",
  local: "本地自有池（网关 + 宿主原生）",
  "local-gateway": "本机网关池",
  "host-native": "宿主自有模型档位",
};

const customRoleLabels = {
  manager: "Manager / 总规划",
  team_leader: "Team Leader / 协调",
  coding_implementer: "复杂编码实现",
  coding_investigator: "长上下文调查",
  coding_reviewer: "独立只读审查",
  fast_worker: "快速轻量任务",
  visual_planner: "视觉规划",
};

function setCustomModelsStatus(message, tone = "neutral") {
  const box = el("custom-models-status");
  box.textContent = message;
  box.dataset.tone = tone;
  box.hidden = !message;
}

function setCustomModelsBusy(busy) {
  state.customModelsBusy = busy;
  el("custom-sync-powertools").disabled = Boolean(busy);
  el("custom-route-preview").disabled = Boolean(busy);
  el("custom-provider-test").disabled = Boolean(busy);
  el("custom-provider-fetch").disabled = Boolean(busy);
  el("custom-provider-save").disabled = Boolean(busy);
  el("custom-split-save").disabled = Boolean(busy);
}

function setCustomProviderTestResult(message, tone = "neutral") {
  const box = el("custom-provider-test-result");
  box.textContent = message;
  box.dataset.tone = tone;
  box.hidden = !message;
}

function parseModelMappingInput(text) {
  const mapping = {};
  for (const rawLine of String(text || "").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) throw new Error("模型映射每行格式需为「别名=上游模型」：" + line);
    const alias = line.slice(0, eq).trim();
    const target = line.slice(eq + 1).trim();
    if (!alias || !target) throw new Error("模型映射别名与目标均不能为空：" + line);
    mapping[alias] = target;
  }
  return mapping;
}

function renderCustomRolePools(splitPolicy) {
  const container = el("custom-role-pools");
  const rolePools = splitPolicy?.rolePools && typeof splitPolicy.rolePools === "object" ? splitPolicy.rolePools : {};
  el("custom-include-host-native").checked = splitPolicy?.includeHostNative !== false;
  if (el("custom-force-routing-mode")) {
    const mode = splitPolicy?.forceRoutingMode || (splitPolicy?.forceRouting === false ? "off" : "light");
    el("custom-force-routing-mode").value = mode;
  }
  el("custom-default-pool").value = splitPolicy?.defaultPool || "auto";
  const rows = Object.keys(customRoleLabels).map(roleId => {
    const row = node("div", undefined, "custom-role-row");
    const lbl = node("label", customRoleLabels[roleId]);
    lbl.setAttribute("for", "custom-role-select-" + roleId);
    const select = node("select");
    select.id = "custom-role-select-" + roleId;
    select.dataset.customRolePool = roleId;
    for (const [val, text] of Object.entries(customPoolNames)) {
      const opt = node("option", text);
      opt.value = val;
      select.append(opt);
    }
    select.value = rolePools[roleId] || "auto";
    row.append(lbl, select);
    return row;
  });
  container.replaceChildren(...rows);
}

function renderCustomProvidersList(store) {
  const providers = Array.isArray(store?.providers) ? store.providers : [];
  const rows = providers.map(prov => {
    const item = node("li", undefined, "review-model-item");
    const head = node("div", undefined, "review-model-identity");
    const title = node("strong", (prov.name || prov.id) + " (" + prov.id + ")", "identifier");
    const badge = node("span", (prov.source === "powertools" ? "Powertools 同步" : "手动添加") + " · " + prov.protocol + (prov.enabled === false ? " · 已停用" : ""), "review-model-state");
    badge.dataset.tone = prov.enabled === false ? "warning" : "positive";
    head.append(title, badge);
    item.append(head);
    const mappingCount = Object.keys(prov.modelMapping || {}).length;
    const hasPowertoolsCred = prov.source === "powertools" && Boolean(prov.hasApiKey);
    const hasEnvCred = Boolean(prov.tokenEnv && prov.hasEnvSecret === true);
    const hasUsableCred = Boolean(prov.hasLocalSecret || hasPowertoolsCred || hasEnvCred);
    if (prov.enabled !== false && !hasUsableCred) {
      const warnBadge = node("span", prov.tokenEnv ? "环境变量未设（将报 401）" : "缺少密钥（将报 401）", "review-model-state");
      warnBadge.dataset.tone = "warning";
      head.append(warnBadge);
    }
    const keyLabel = prov.hasLocalSecret
      ? "已存本机加密凭据"
      : (hasPowertoolsCred
        ? "已关联 Powertools 密钥"
        : (prov.tokenEnv
          ? `环境变量 ${prov.tokenEnv}${prov.hasEnvSecret === false ? "（未设置）" : ""}`
          : "未配置密钥"));
    item.append(node("p", `${prov.baseUrl} · ${(prov.models || []).length} 个模型 · ${mappingCount} 条映射 · ${keyLabel}`, "review-model-reason"));
    if (Array.isArray(prov.models) && prov.models.length) {
      item.append(node("p", "模型：" + prov.models.slice(0, 12).join(", ") + (prov.models.length > 12 ? " …" : ""), "review-model-reason"));
    }
    const actions = node("div", undefined, "muse-actions");
    const testBtn = node("button", "测试连接");
    testBtn.type = "button";
    testBtn.dataset.customProviderTest = prov.id;
    const syncBtn = node("button", "同步模型");
    syncBtn.type = "button";
    syncBtn.dataset.customProviderSync = prov.id;
    const editBtn = node("button", "编辑");
    editBtn.type = "button";
    editBtn.dataset.customProviderEdit = prov.id;
    const toggleBtn = node("button", prov.enabled === false ? "启用" : "停用");
    toggleBtn.type = "button";
    toggleBtn.dataset.customProviderToggle = prov.id;
    const delBtn = node("button", "删除");
    delBtn.type = "button";
    delBtn.dataset.customProviderDelete = prov.id;
    actions.append(testBtn, syncBtn, editBtn, toggleBtn);
    if (prov.hasLocalSecret) {
      const clearKeyBtn = node("button", "清除密钥");
      clearKeyBtn.type = "button";
      clearKeyBtn.dataset.customProviderClearSecret = prov.id;
      actions.append(clearKeyBtn);
    }
    actions.append(delBtn);
    item.append(actions);
    return item;
  });
  showCollection("custom-provider-list", "custom-providers-empty", rows, "尚未配置自定义供应商或模型。");
}

function renderHostModelsSummary(doc) {
  const box = el("custom-host-models-summary");
  if (!box) return;
  const hostModelsDoc = doc?.hostModels || {};
  const activeHost = hostModelsDoc.activeHost
    || (Array.isArray(hostModelsDoc.hosts) ? (hostModelsDoc.hosts.find(h => h.isCurrent) || hostModelsDoc.hosts[0]) : null);
  const quotaSummary = doc?.quotaSummary || null;
  if (!activeHost && !quotaSummary) {
    box.replaceChildren();
    box.hidden = true;
    return;
  }

  const cards = [];
  const hostId = activeHost?.host || hostModelsDoc.currentHost || "antigravity";
  const hostName = activeHost?.hostName || "宿主原生";
  const hn = quotaSummary?.hostNative || {};
  const planCard = node("article", undefined, "quota-card");
  const planHead = node("div", undefined, "quota-card-head");
  planHead.append(node("strong", `本地套餐与额度 · ${hostName}`));
  const hasQuotaPct = hostId === "antigravity" && hn.minPct != null;
  const planBadgeText = hasQuotaPct
    ? `最低 ${hn.minPct}%`
    : (activeHost?.available ? `已识别 ${activeHost.modelCount || 0} 个模型` : (activeHost?.installed ? "已识别 · 无模型" : "未配置"));
  const planBadge = node("span", planBadgeText, "status-dot");
  planBadge.dataset.tone = hasQuotaPct
    ? (hn.overallTone === "critical" ? "negative" : (hn.overallTone === "warning" ? "warning" : "positive"))
    : (activeHost?.available ? "positive" : "neutral");
  planHead.append(planBadge);
  planCard.append(planHead);

  if (hostId === "antigravity") {
    const groupList = quotaGroupsNode(hn);
    if (groupList) {
      planCard.append(groupList);
    } else {
      planCard.append(node("p", "未读到本机 Antigravity 实时额度采样；仍使用已识别的宿主模型。", "detail"));
    }
  } else if (activeHost?.defaultModel) {
    planCard.append(node("p", `当前默认模型：${activeHost.defaultModel}${activeHost.reason ? ` · ${activeHost.reason}` : ""}`, "detail"));
  } else if (activeHost?.reason) {
    planCard.append(node("p", activeHost.reason, "detail"));
  }

  const activeModels = Array.isArray(activeHost?.models) ? activeHost.models : [];
  if (activeModels.length) {
    const names = activeModels
      .slice(0, 6)
      .map(m => (hostId === "antigravity" ? (m.displayName || m.upstreamModel || m.id) : (m.upstreamModel || m.displayName || m.id)))
      .join("、");
    planCard.append(node("p", `可用模型（${activeModels.length}）：${names}${activeModels.length > 6 ? " …" : ""}`, "detail"));
  }
  cards.push(planCard);

  const gwCard = buildGatewayQuotaCard(quotaSummary?.localGateway);
  if (gwCard) cards.push(gwCard);

  const cpCard = buildCustomPoolCard(quotaSummary?.customPool);
  if (cpCard) cards.push(cpCard);

  box.replaceChildren(...cards);
  box.hidden = false;
}

function renderCustomPoolModels(pools) {
  const items = [];
  for (const [defaultLabel, tone, list] of [
    ["宿主原生", "positive", pools?.hostNative || []],
    ["自定义 API 池", "positive", pools?.custom || []],
    ["本机实时网关池", "neutral", pools?.localGateway || []],
  ]) {
    for (const model of list.slice(0, 120)) {
      const row = node("li", undefined, "review-model-item");
      const head = node("div", undefined, "review-model-identity");
      const titleText = model.displayName && model.displayName !== model.id ? `${model.displayName}（${model.id}）` : model.id;
      head.append(node("strong", titleText, "identifier"));
      const groupLabel = (model.channel === "host-native" || String(model.id || "").startsWith("host-native/"))
        ? hostNativeShortTag(model)
        : defaultLabel;
      const badge = node("span", `${groupLabel} · ${model.executionTransport}`, "review-model-state");
      badge.dataset.tone = tone;
      head.append(badge);
      row.append(head);
      const srcSuffix = model.modelSource ? ` · 来源 ${model.modelSource}` : "";
      row.append(node("p", `渠道 ${model.channel} · 上游 ${model.upstreamModel || model.id} · 协议 ${model.protocol}${srcSuffix}`, "review-model-reason"));
      items.push(row);
    }
  }
  showCollection("custom-pool-models-list", "custom-pool-models-empty", items, "当前双池暂无可用模型。");
}

function renderCustomModelsDoc(doc, { statusMessage = "", statusTone = "neutral" } = {}) {
  if (!doc || typeof doc !== "object") return;
  state.customModelsDoc = doc;
  state.customModelsLoaded = true;
  const pt = doc.powertools || {};
  const ptProviders = Array.isArray(pt.providers) ? pt.providers : [];
  el("custom-powertools-status").textContent = pt.available
    ? `已检测到 Powertools 配置：${ptProviders.length} 个供应商（${ptProviders.map(p => p.name).join("、") || "无"}）`
    : (pt.error || "未检测到本机 Powertools 自定义供应商文件。");
  const secNote = el("custom-secret-storage-note");
  if (secNote && doc.secretStorage?.label) {
    secNote.textContent = `当前凭据后端：${doc.secretStorage.label}；取消勾选则仅用于本次测试。`;
  }
  const counts = doc.pools?.counts || {};
  el("custom-pool-summary").textContent = `当前实时池统计：自定义模型 ${counts.custom || 0} · 本机实时网关 ${counts.localGateway || 0} · 宿主原生 ${counts.hostNative || 0}`;
  const activeHost = doc.hostModels?.activeHost
    || (Array.isArray(doc.hostModels?.hosts) ? (doc.hostModels.hosts.find(h => h.isCurrent) || doc.hostModels.hosts[0]) : null);
  const hostText = activeHost
    ? `当前自动识别宿主 ${activeHost.hostName} (${activeHost.modelCount || counts.hostNative || 0})`
    : "当前宿主原生模型";
  const catSrc = doc.catalogInfo?.source;
  const liveErr = doc.catalogInfo?.liveError;
  if (catSrc === "live") {
    el("custom-catalog-origin").textContent = `当前仅展示实时可用目录：${hostText}、已保存自定义渠道与本机实时网关（已隐藏离线历史快照）。`;
  } else if (catSrc === "live-error") {
    el("custom-catalog-origin").textContent = `本机实时网关拉取失败（${liveErr || "连接异常"}），已隐藏离线历史快照；当前展示 ${hostText} 与已配置自定义渠道。`;
  } else {
    el("custom-catalog-origin").textContent = `当前仅展示实时可用模型：${hostText} 与已配置自定义渠道（已隐藏离线历史快照）。`;
  }
  renderHostModelsSummary(doc);
  renderCustomProvidersList(doc.store);
  renderCustomRolePools(doc.store?.splitPolicy);
  renderCustomPoolModels(doc.pools);
  if (statusMessage) setCustomModelsStatus(statusMessage, statusTone);
}

function renderCustomRoutePreview(routeDoc) {
  const roles = routeDoc?.roles && typeof routeDoc.roles === "object" ? Object.values(routeDoc.roles) : [];
  const items = roles.map(role => {
    const row = node("li", undefined, "review-model-item");
    const head = node("div", undefined, "review-model-identity");
    const sel = role.selected;
    head.append(node("strong", `${role.role} → ${sel ? sel.model : "无合格候选"}`, "identifier"));
    const badge = node("span", sel ? `${sel.pool === "custom" ? "自定义池" : "本地自有池"} · ${sel.executionTransport}` : "未命中", "review-model-state");
    badge.dataset.tone = sel ? (sel.pool === "custom" ? "positive" : "neutral") : "warning";
    head.append(badge);
    row.append(head);
    row.append(node("p", role.selectionReason || (role.warnings || []).join("；"), "review-model-reason"));
    return row;
  });
  showCollection("custom-route-preview-list", "custom-route-preview-empty", items, "未返回路由角色结果。");
}

async function loadCustomModels() {
  if (!state.ready || state.customModelsBusy || state.customModelsLoading) return;
  state.customModelsLoading = true;
  try {
    const response = await fetch("/api/custom-models", { cache: "no-store", signal: AbortSignal.timeout(6000) });
    const payload = await responsePayload(response);
    if (!response.ok) throw new Error(responseMessage(payload, "自定义模型读取失败。"));
    state.customModelsLastLoadedAt = Date.now();
    renderCustomModelsDoc(payload);
  } catch (error) {
    setCustomModelsStatus(error?.message || "自定义模型读取失败。", "negative");
  } finally {
    state.customModelsLoading = false;
  }
}

async function saveCustomModelsStore(nextStore, successMessage, { postSaveSecret = null } = {}) {
  setCustomModelsBusy("save");
  setCustomModelsStatus("正在保存配置。", "neutral");
  let savedConfigPayload = null;
  try {
    savedConfigPayload = await reviewMutation("/api/custom-models", nextStore);
    let finalPayload = savedConfigPayload;
    if (postSaveSecret && postSaveSecret.providerId && postSaveSecret.apiKey) {
      finalPayload = await reviewMutation("/api/custom-models/provider-secret", postSaveSecret);
    }
    renderCustomModelsDoc(finalPayload, { statusMessage: successMessage, statusTone: "positive" });
    loadReviewSettings();
    return true;
  } catch (error) {
    if (savedConfigPayload) {
      renderCustomModelsDoc(savedConfigPayload, {
        statusMessage: `渠道配置已保存，但加密凭据保存失败：${error?.message || "未知错误"}`,
        statusTone: "warning",
      });
      return false;
    }
    setCustomModelsStatus(error?.message || "保存失败。", "negative");
    return false;
  } finally {
    setCustomModelsBusy("");
  }
}

async function clearCustomProviderSecret(pid) {
  if (!state.ready || state.customModelsBusy || !pid) return;
  setCustomModelsBusy("save");
  setCustomModelsStatus(`正在清除渠道 ${pid} 的本机加密密钥...`, "neutral");
  try {
    const payload = await reviewMutation("/api/custom-models/provider-secret", {
      providerId: pid,
      action: "delete",
      apiKey: "",
    });
    renderCustomModelsDoc(payload, { statusMessage: `已清除渠道 ${pid} 的本机加密密钥。`, statusTone: "positive" });
    loadReviewSettings();
  } catch (error) {
    setCustomModelsStatus(error?.message || "清除密钥失败。", "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

async function syncPowertoolsProviders() {
  if (!state.ready || state.customModelsBusy) return;
  setCustomModelsBusy("sync");
  setCustomModelsStatus("正在从 Powertools 同步自定义供应商。", "neutral");
  try {
    const payload = await reviewMutation("/api/custom-models/sync-powertools", {});
    const synced = payload.sync || {};
    renderCustomModelsDoc(payload, {
      statusMessage: `同步完成：${synced.syncedProviders || 0} 个供应商，共 ${synced.syncedModels || 0} 个模型（密钥保持原位未外泄）。`,
      statusTone: "positive",
    });
    loadReviewSettings();
  } catch (error) {
    setCustomModelsStatus(error?.message || "同步失败。", "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

async function previewCustomSplitRoute() {
  if (!state.ready || state.customModelsBusy) return;
  setCustomModelsBusy("preview");
  setCustomModelsStatus("正在计算路由拆分结果。", "neutral");
  try {
    const payload = await reviewMutation("/api/custom-models/preview-route", {});
    if (payload.document) renderCustomModelsDoc(payload.document);
    if (payload.route) renderCustomRoutePreview(payload.route);
    setCustomModelsStatus("路由拆分预览已更新。", "positive");
  } catch (error) {
    setCustomModelsStatus(error?.message || "路由预览失败。", "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

function collectCustomProviderTestPayload() {
  const id = el("custom-provider-id").value.trim();
  const protocol = el("custom-provider-protocol").value;
  const baseUrl = el("custom-provider-baseurl").value.trim();
  const tokenEnv = el("custom-provider-tokenenv").value.trim() || null;
  const apiKey = el("custom-provider-apikey").value.trim();
  const models = el("custom-provider-models").value.split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean);
  if (!baseUrl && !id) throw new Error("请先填写接口地址（或选择已有渠道 ID）。");
  const payload = { protocol, baseUrl, tokenEnv, models };
  if (id) payload.providerId = id;
  if (apiKey) payload.apiKey = apiKey;
  return payload;
}

async function testCustomProviderConnection(overridePayload = null) {
  if (!state.ready || state.customModelsBusy) return;
  try {
    const payload = overridePayload || collectCustomProviderTestPayload();
    setCustomModelsBusy("test");
    setCustomProviderTestResult("正在测试连接与对话探针...", "neutral");
    const result = await reviewMutation("/api/custom-models/test-provider", payload, 25000);
    if (!result.ok) {
      let msg = "连接失败：" + (result.error || "上游返回错误");
      if (result.modelsOk && Array.isArray(result.modelsPreview) && result.modelsPreview.length) {
        msg += "｜已发现模型示例：" + result.modelsPreview.slice(0, 8).join(", ") + "（可先点「同步上游模型」导入后保存或调整顺序）";
      }
      setCustomProviderTestResult(msg, "negative");
      setCustomModelsStatus("自定义渠道测试连接失败。", "negative");
      return;
    }
    setCustomProviderTestResult(result.message || "连接测试通过。", "positive");
    setCustomModelsStatus("自定义渠道连接测试通过。", "positive");
  } catch (error) {
    const msg = error?.message || "测试请求参数有误。";
    setCustomProviderTestResult(msg, "negative");
    setCustomModelsStatus(msg, "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

async function fetchCustomProviderUpstreamModels() {
  if (!state.ready || state.customModelsBusy) return;
  try {
    const payload = collectCustomProviderTestPayload();
    setCustomModelsBusy("fetch");
    setCustomProviderTestResult("正在从上游 /models 同步模型列表...", "neutral");
    const result = await reviewMutation("/api/custom-models/fetch-models", payload, 15000);
    if (!result.ok) {
      setCustomProviderTestResult("同步模型失败：" + (result.error || "无法拉取上游模型"), "negative");
      setCustomModelsStatus("同步上游模型失败。", "negative");
      return;
    }
    const fetched = Array.isArray(result.models) ? result.models : [];
    const existing = el("custom-provider-models").value.split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean);
    const seen = new Set();
    const merged = [];
    for (const mid of [...fetched, ...existing]) {
      const low = mid.toLowerCase();
      if (!seen.has(low)) {
        seen.add(low);
        merged.push(mid);
      }
    }
    el("custom-provider-models").value = merged.join(", ");
    if (result.modelMeta && typeof result.modelMeta === "object") {
      state.customFetchedModelMeta = { ...state.customFetchedModelMeta, ...result.modelMeta };
    }
    setCustomProviderTestResult(result.message || `已同步 ${fetched.length} 个模型，已填入上方模型输入框，点击保存即可生效。`, "positive");
    setCustomModelsStatus(`已拉取 ${fetched.length} 个上游模型。`, "positive");
  } catch (error) {
    const msg = error?.message || "拉取模型参数有误。";
    setCustomProviderTestResult(msg, "negative");
    setCustomModelsStatus(msg, "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

async function syncExistingProviderModels(pid) {
  if (!state.ready || state.customModelsBusy) return;
  const current = state.customModelsDoc?.store;
  const prov = (current?.providers || []).find(p => p.id === pid);
  if (!prov) return;
  setCustomModelsBusy("sync-row");
  setCustomProviderTestResult(`正在同步渠道 ${pid} 的上游模型...`, "neutral");
  try {
    const inlineKey = el("custom-provider-id").value.trim() === pid ? el("custom-provider-apikey").value.trim() : "";
    const reqPayload = { providerId: pid, protocol: prov.protocol, baseUrl: prov.baseUrl };
    if (prov.tokenEnv) reqPayload.tokenEnv = prov.tokenEnv;
    if (inlineKey) reqPayload.apiKey = inlineKey;
    const result = await reviewMutation("/api/custom-models/fetch-models", reqPayload);
    if (!result.ok) {
      setCustomProviderTestResult(`渠道 ${pid} 同步失败：` + (result.error || "上游请求失败"), "negative");
      return;
    }
    const fetched = Array.isArray(result.models) ? result.models : [];
    if (!fetched.length) {
      setCustomProviderTestResult(`渠道 ${pid} 连接正常，但未返回可用模型。`, "warning");
      return;
    }
    const mergedMeta = { ...(prov.modelMeta || {}), ...(result.modelMeta || {}) };
    const nextProviders = (current.providers || []).map(item =>
      item.id === pid ? { ...item, models: fetched, modelMeta: mergedMeta } : item
    );
    await saveCustomModelsStore({ ...current, providers: nextProviders }, `已同步渠道 ${pid}：共 ${fetched.length} 个上游模型。`);
    setCustomProviderTestResult(result.message || `渠道 ${pid} 已更新 ${fetched.length} 个模型。`, "positive");
  } catch (error) {
    setCustomProviderTestResult(error?.message || "同步失败。", "negative");
  } finally {
    setCustomModelsBusy("");
  }
}

async function submitCustomProvider(event) {
  event.preventDefault();
  if (!state.ready || state.customModelsBusy) return;
  try {
    const current = state.customModelsDoc?.store || { schemaVersion: 1, splitPolicy: { includeHostNative: true, defaultPool: "auto", rolePools: {} }, providers: [], customModels: [] };
    const id = el("custom-provider-id").value.trim();
    const name = el("custom-provider-name").value.trim() || id;
    const protocol = el("custom-provider-protocol").value;
    const baseUrl = el("custom-provider-baseurl").value.trim();
    const tokenEnv = el("custom-provider-tokenenv").value.trim() || null;
    const ctxVal = Number(el("custom-provider-context").value.trim());
    const models = el("custom-provider-models").value.split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean);
    const modelMapping = parseModelMappingInput(el("custom-provider-mapping").value);
    if (!id) throw new Error("请填写渠道 ID。");
    if (!models.length && !Object.keys(modelMapping).length) throw new Error("请至少填写一个模型 ID 或映射条目，或先点击「同步上游模型」。");
    const existing = (current.providers || []).find(p => p.id.toLowerCase() === id.toLowerCase());
    const prevMeta = existing?.modelMeta || {};
    const nextMeta = {};
    for (const mid of [...models, ...Object.keys(modelMapping)]) {
      if (state.customFetchedModelMeta[mid]) nextMeta[mid] = state.customFetchedModelMeta[mid];
      else if (prevMeta[mid]) nextMeta[mid] = prevMeta[mid];
    }
    const entry = {
      id,
      name,
      source: existing?.source || "manual",
      ...(existing?.powertoolsProviderId ? { powertoolsProviderId: existing.powertoolsProviderId } : {}),
      ...(existing?.source === "powertools" && existing?.hasApiKey !== undefined ? { hasApiKey: existing.hasApiKey } : {}),
      protocol,
      baseUrl,
      tokenEnv,
      enabled: existing ? existing.enabled !== false : true,
      models,
      modelMapping,
      modelMeta: nextMeta,
      defaultContextWindow: Number.isInteger(ctxVal) && ctxVal >= 1024 ? ctxVal : 128000,
      defaultSupportsTools: existing?.defaultSupportsTools ?? true,
    };
    const nextProviders = (current.providers || []).filter(p => p.id.toLowerCase() !== id.toLowerCase());
    nextProviders.push(entry);
    const enteredKey = el("custom-provider-apikey").value.trim();
    const shouldPersistSecret = Boolean(enteredKey && el("custom-provider-save-secret")?.checked);
    const statusMsg = shouldPersistSecret
      ? `已保存自定义渠道 ${name}，并将密钥加密写入本机凭据库（未进入 custom-models.json）。`
      : (enteredKey
        ? `已保存自定义渠道 ${name}（未持久化任何临时测试密钥）。`
        : `已保存自定义渠道 ${name}。`);
    const ok = await saveCustomModelsStore(
      { ...current, providers: nextProviders },
      statusMsg,
      shouldPersistSecret ? { postSaveSecret: { providerId: id, apiKey: enteredKey } } : {},
    );
    if (ok) el("custom-provider-apikey").value = "";
  } catch (error) {
    setCustomModelsStatus(error?.message || "渠道输入格式有误。", "negative");
  }
}

async function submitCustomSplitPolicy(event) {
  event.preventDefault();
  if (!state.ready || state.customModelsBusy) return;
  const current = state.customModelsDoc?.store || { schemaVersion: 1, splitPolicy: {}, providers: [], customModels: [] };
  const rolePools = {};
  for (const roleId of Object.keys(customRoleLabels)) {
    const select = el("custom-role-select-" + roleId);
    rolePools[roleId] = select?.value || "auto";
  }
  const forceRoutingMode = el("custom-force-routing-mode")?.value || "light";
  const splitPolicy = {
    includeHostNative: el("custom-include-host-native").checked === true,
    forceRouting: forceRoutingMode !== "off",
    forceRoutingMode,
    defaultPool: el("custom-default-pool").value || "auto",
    rolePools,
  };
  await saveCustomModelsStore({ ...current, splitPolicy }, "已保存自定义池与本地自有池拆分策略。");
}

function handleCustomProviderAction(event) {
  const testBtn = event.target.closest?.("[data-custom-provider-test]");
  const syncBtn = event.target.closest?.("[data-custom-provider-sync]");
  const editBtn = event.target.closest?.("[data-custom-provider-edit]");
  const toggleBtn = event.target.closest?.("[data-custom-provider-toggle]");
  const clearSecretBtn = event.target.closest?.("[data-custom-provider-clear-secret]");
  const delBtn = event.target.closest?.("[data-custom-provider-delete]");
  const current = state.customModelsDoc?.store;
  if (!current || (!testBtn && !syncBtn && !editBtn && !toggleBtn && !clearSecretBtn && !delBtn)) return;
  if (testBtn) {
    const pid = testBtn.dataset.customProviderTest;
    const prov = (current.providers || []).find(p => p.id === pid);
    if (prov) {
      const inlineKey = el("custom-provider-id").value.trim() === pid ? el("custom-provider-apikey").value.trim() : "";
      testCustomProviderConnection({
        providerId: pid,
        protocol: prov.protocol,
        baseUrl: prov.baseUrl,
        ...(prov.tokenEnv ? { tokenEnv: prov.tokenEnv } : {}),
        ...(inlineKey ? { apiKey: inlineKey } : {}),
      });
    }
  } else if (syncBtn) {
    syncExistingProviderModels(syncBtn.dataset.customProviderSync);
  } else if (editBtn) {
    const pid = editBtn.dataset.customProviderEdit;
    const prov = (current.providers || []).find(p => p.id === pid);
    if (prov) {
      el("custom-provider-id").value = prov.id || "";
      el("custom-provider-name").value = prov.name || prov.id || "";
      el("custom-provider-protocol").value = prov.protocol || "openai";
      el("custom-provider-baseurl").value = prov.baseUrl || "";
      el("custom-provider-tokenenv").value = prov.tokenEnv || "";
      el("custom-provider-context").value = prov.defaultContextWindow || 200000;
      el("custom-provider-models").value = (prov.models || []).join(", ");
      el("custom-provider-mapping").value = Object.entries(prov.modelMapping || {}).map(([k, v]) => `${k}=${v}`).join("\n");
      setCustomProviderTestResult(`已将渠道 ${pid} 填入表单，可修改、测试连接或同步模型后保存。`, "neutral");
    }
  } else if (toggleBtn) {
    const pid = toggleBtn.dataset.customProviderToggle;
    const providers = (current.providers || []).map(p => p.id === pid ? { ...p, enabled: p.enabled === false } : p);
    saveCustomModelsStore({ ...current, providers }, `已切换渠道 ${pid} 状态。`);
  } else if (clearSecretBtn) {
    clearCustomProviderSecret(clearSecretBtn.dataset.customProviderClearSecret);
  } else if (delBtn) {
    const pid = delBtn.dataset.customProviderDelete;
    const providers = (current.providers || []).filter(p => p.id !== pid);
    const customModels = (current.customModels || []).filter(m => m.providerId !== pid);
    saveCustomModelsStore({ ...current, providers, customModels }, `已删除自定义渠道 ${pid}。`);
  }
}

async function start() {
  if (location.origin && typeof location.replace === "function" && await resolveRuntime()) return;
  state.ready = true;
  refresh();
  loadUpstreamComponents();
  loadReviewSettings();
  if (requestedViewFromLocation() === "custom-models") loadCustomModels();
  if (requestedViewFromLocation() === "projects") loadAgentPaths();
  loadMuseBrowser();
}

const agentPathSourceLabels = {
  configured: "已指定",
  "follow-install-dir": "随安装目录",
  "agent-software": "所在 Agent 软件目录",
  "follow-runtime": "跟随当前 Agent 软件目录",
  "default-root": "默认软件根目录",
};

function setAgentPathsStatus(message, tone = "neutral") {
  const box = el("agent-paths-status");
  box.textContent = message || "";
  box.dataset.tone = tone;
  box.hidden = !message;
}

function setAgentPathsBusy(kind) {
  state.agentPathsBusy = kind || "";
  const disabled = Boolean(kind);
  el("agent-paths-save-defaults").disabled = disabled;
  el("agent-path-save").disabled = disabled;
  el("agent-diag-run").disabled = disabled;
}

function renderAgentPathDiagnostics(result) {
  const box = el("agent-diag-result");
  if (!result || typeof result !== "object") {
    box.replaceChildren();
    box.hidden = true;
    return;
  }
  const cCheck = result.cDriveCheck || {};
  const tone = result.overrideToSystemDrive
    ? "warning"
    : ((result.isSystemDrive && !cCheck.mustUseSystemDrive) ? "warning" : (result.hasNonAscii || result.hasShellSpecials ? "neutral" : "positive"));
  const head = node("div", undefined, "review-model-identity");
  head.append(node("strong", `最终生效路径：${result.effectiveTarget || dash}`, "identifier"));
  const badgeText = result.overrideToSystemDrive
    ? "强依赖系统盘（已忽略其他盘，强制装 C 盘）"
    : (cCheck.mustUseSystemDrive ? "允许系统盘（系统强依赖）" : "非强依赖系统盘（有指定用指定，未设随 Agent 软件目录）");
  const badge = node("span", badgeText, "review-model-state");
  badge.dataset.tone = result.overrideToSystemDrive ? "warning" : (cCheck.mustUseSystemDrive ? "neutral" : (result.isSystemDrive ? "warning" : "positive"));
  head.append(badge);

  const summary = node("p", `${cCheck.reason || ""} ${result.summary || ""}`.trim(), "review-model-reason");
  summary.dataset.tone = tone;
  const children = [head, summary];
  if (Array.isArray(result.strategies) && result.strategies.length) {
    const list = node("ul", undefined, "agent-diag-list");
    for (const st of result.strategies) {
      const li = node("li");
      li.append(node("strong", st.title || ""));
      if (st.detail) li.append(node("span", "：" + st.detail));
      if (st.command) li.append(node("code", st.command, "agent-diag-cmd"));
      list.append(li);
    }
    children.push(list);
  }
  box.replaceChildren(...children);
  box.hidden = false;
}

function renderAgentPathsDoc(doc, { statusMessage = "", statusTone = "neutral" } = {}) {
  if (!doc || typeof doc !== "object") return;
  state.agentPathsDoc = doc;
  state.agentPathsLoaded = true;
  const store = doc.store || {};
  el("agent-default-install-root").value = store.defaultInstallRoot || "";
  el("agent-prefer-install-dir").checked = store.preferInstallDirForData !== false;

  const list = Array.isArray(doc.resolved) ? doc.resolved : [];
  const rows = list.map(entry => {
    const item = node("li", undefined, "review-model-item");
    const head = node("div", undefined, "review-model-identity");
    head.append(node("strong", `${entry.name || entry.id} (${entry.id})`, "identifier"));
    const dataSrcText = agentPathSourceLabels[entry.dataSource] || entry.dataSource || "未知";
    const compat = entry.dataCompat || {};
    const badge = node("span", `数据：${dataSrcText}${compat.hasNonAscii || compat.hasShellSpecials ? " · 含中文/符号" : ""}`, "review-model-state");
    badge.dataset.tone = compat.isSystemDrive && !compat.cDriveCheck?.mustUseSystemDrive ? "warning" : "positive";
    head.append(badge);
    item.append(head);
    const installText = entry.effectiveInstallDir || "当前所在 Agent 软件目录";
    const dataText = entry.effectiveDataDir || "当前所在 Agent 软件目录";
    item.append(node("p", `安装目录：${installText}（${agentPathSourceLabels[entry.installSource] || entry.installSource || "—"}）`, "review-model-reason"));
    item.append(node("p", `数据目录：${dataText}`, "review-model-reason"));
    if (compat.summary) item.append(node("p", compat.summary, "review-model-reason"));
    const actions = node("div", undefined, "muse-actions");
    const editBtn = node("button", "编辑目录");
    editBtn.type = "button";
    editBtn.dataset.agentPathEdit = entry.id;
    const diagBtn = node("button", "检查中文/C 盘兼容");
    diagBtn.type = "button";
    diagBtn.dataset.agentPathDiag = entry.id;
    actions.append(editBtn, diagBtn);
    item.append(actions);
    return item;
  });
  showCollection("agent-paths-list", "agent-paths-empty", rows, "暂未检测到 Agent 目录配置。");
  if (statusMessage) setAgentPathsStatus(statusMessage, statusTone);
  else if (doc.error) setAgentPathsStatus(doc.error, "warning");
}

async function loadAgentPaths() {
  if (!state.ready || state.agentPathsBusy) return;
  try {
    const response = await fetch("/api/agent-paths", { cache: "no-store", signal: AbortSignal.timeout(5000) });
    const payload = await responsePayload(response);
    if (!response.ok) throw new Error(responseMessage(payload, "读取 Agent 目录配置失败。"));
    renderAgentPathsDoc(payload);
  } catch (error) {
    setAgentPathsStatus(error?.message || "读取 Agent 目录配置失败。", "negative");
  }
}

async function saveAgentPathsPayload(nextStore, successMessage) {
  setAgentPathsBusy("save");
  setAgentPathsStatus("正在保存 Agent 目录配置...", "neutral");
  try {
    const payload = await reviewMutation("/api/agent-paths", nextStore);
    renderAgentPathsDoc(payload, { statusMessage: successMessage, statusTone: "positive" });
  } catch (error) {
    setAgentPathsStatus(error?.message || "保存 Agent 目录配置失败。", "negative");
  } finally {
    setAgentPathsBusy("");
  }
}

async function submitAgentDefaults(event) {
  event.preventDefault();
  if (!state.ready || state.agentPathsBusy) return;
  const current = state.agentPathsDoc?.store || { schemaVersion: 1, agents: [] };
  const defaultInstallRoot = el("agent-default-install-root").value.trim() || null;
  const preferInstallDirForData = el("agent-prefer-install-dir").checked === true;
  await saveAgentPathsPayload({
    ...current,
    defaultInstallRoot,
    preferInstallDirForData,
  }, "已保存默认安装根与随目录存储策略。");
}

async function submitAgentPathEntry(event) {
  event.preventDefault();
  if (!state.ready || state.agentPathsBusy) return;
  const current = state.agentPathsDoc?.store || { schemaVersion: 1, agents: [] };
  const id = el("agent-path-id").value.trim();
  const name = el("agent-path-name").value.trim() || null;
  const installDir = el("agent-path-install").value.trim() || null;
  const dataDir = el("agent-path-data").value.trim() || null;
  if (!id) {
    setAgentPathsStatus("请先填写 Agent ID。", "negative");
    return;
  }
  const existing = (current.agents || []).find(item => item.id.toLowerCase() === id.toLowerCase());
  const nextEntry = {
    id,
    name: name || existing?.name || id,
    installDir,
    dataDir,
    notes: existing?.notes || null,
  };
  const nextAgents = (current.agents || []).filter(item => item.id.toLowerCase() !== id.toLowerCase());
  nextAgents.push(nextEntry);
  await saveAgentPathsPayload({ ...current, agents: nextAgents }, `已保存 ${id} 目录配置。`);
}

async function runAgentPathDiagnose(event, overridePayload = null) {
  if (event) event.preventDefault();
  if (!state.ready || state.agentPathsBusy) return;
  setAgentPathsBusy("diag");
  try {
    const payload = overridePayload || {
      componentName: el("agent-diag-component").value.trim(),
      targetPath: el("agent-diag-path").value.trim() || null,
      systemOnly: el("agent-diag-system-only").checked === true,
    };
    const result = await reviewMutation("/api/agent-paths/diagnose", payload);
    renderAgentPathDiagnostics(result);
    setAgentPathsStatus("安装前环境与路径兼容判断完成。", "positive");
  } catch (error) {
    setAgentPathsStatus(error?.message || "路径兼容检查失败。", "negative");
  } finally {
    setAgentPathsBusy("");
  }
}

function handleAgentPathAction(event) {
  const editBtn = event.target.closest?.("[data-agent-path-edit]");
  const diagBtn = event.target.closest?.("[data-agent-path-diag]");
  const list = state.agentPathsDoc?.resolved || [];
  if (!list.length || (!editBtn && !diagBtn)) return;
  const aid = editBtn ? editBtn.dataset.agentPathEdit : diagBtn.dataset.agentPathDiag;
  const entry = list.find(item => item.id === aid);
  if (!entry) return;
  if (editBtn) {
    el("agent-path-id").value = entry.id || "";
    el("agent-path-name").value = entry.name || entry.id || "";
    el("agent-path-install").value = entry.installDir || entry.effectiveInstallDir || "";
    el("agent-path-data").value = entry.dataDir || "";
    setAgentPathsStatus(`已将 ${entry.id} 目录填入表单，修改后保存即可。`, "neutral");
  } else if (diagBtn) {
    el("agent-diag-component").value = entry.id || "";
    el("agent-diag-path").value = entry.effectiveDataDir || "";
    el("agent-diag-system-only").checked = false;
    runAgentPathDiagnose(null, {
      agentId: entry.id,
      componentName: entry.id,
      targetPath: entry.effectiveDataDir,
      systemOnly: false,
    });
  }
}

function parseCssColorLuminance(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim().toLowerCase();
  let r, g, b;
  if (trimmed.startsWith("#")) {
    const hex = trimmed.slice(1);
    if (hex.length === 3) {
      r = parseInt(hex[0] + hex[0], 16);
      g = parseInt(hex[1] + hex[1], 16);
      b = parseInt(hex[2] + hex[2], 16);
    } else if (hex.length >= 6) {
      r = parseInt(hex.slice(0, 2), 16);
      g = parseInt(hex.slice(2, 4), 16);
      b = parseInt(hex.slice(4, 6), 16);
    }
  } else {
    const m = trimmed.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/);
    if (m) {
      r = Number(m[1]);
      g = Number(m[2]);
      b = Number(m[3]);
    }
  }
  if (![r, g, b].every(Number.isFinite)) return null;
  return (0.299 * r + 0.587 * g + 0.114 * b) / 255;
}

function applyThemePreference(pref, { persist = false } = {}) {
  const normalized = pref === "light" || pref === "dark" ? pref : "system";
  state.themePreference = normalized;
  if (persist) {
    try {
      if (typeof localStorage !== "undefined") {
        if (normalized === "system") localStorage.removeItem("coding-hub-theme");
        else localStorage.setItem("coding-hub-theme", normalized);
      }
    } catch {}
  }
  let effective = normalized;
  if (normalized === "system" && typeof state.hostDarkHint === "boolean") {
    effective = state.hostDarkHint ? "dark" : "light";
  }
  const rootEl = typeof document !== "undefined" ? document.documentElement : null;
  if (rootEl && rootEl.dataset) {
    rootEl.dataset.theme = effective;
  }
  const btn = el("theme-toggle");
  if (btn) {
    const labels = {
      system: typeof state.hostDarkHint === "boolean"
        ? `主题：跟随宿主(${state.hostDarkHint ? "深" : "浅"})`
        : "主题：自动",
      light: "主题：浅色",
      dark: "主题：深色",
    };
    btn.textContent = labels[normalized];
  }
}

function initThemeAndLiveSync() {
  let saved = "system";
  try {
    if (typeof localStorage !== "undefined") {
      const stored = localStorage.getItem("coding-hub-theme");
      if (stored === "light" || stored === "dark") saved = stored;
    }
  } catch {}
  applyThemePreference(saved);
  el("theme-toggle")?.addEventListener("click", () => {
    const order = ["system", "dark", "light"];
    const next = order[(order.indexOf(state.themePreference) + 1) % order.length];
    applyThemePreference(next, { persist: true });
  });
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("message", event => {
      if (event.data?.type === "theme-change") {
        const vars = event.data?.payload?.cssVariables || {};
        const lum = parseCssColorLuminance(vars["--background"] || vars["--vscode-editor-background"] || "");
        if (lum !== null) {
          state.hostDarkHint = lum < 0.45;
          applyThemePreference(state.themePreference);
        }
      }
    });
    window.addEventListener("focus", () => {
      if (!state.ready || document.hidden) return;
      if (Date.now() - state.lastFocusRefreshAt >= 1200) {
        refresh({ fresh: true });
        const view = requestedViewFromLocation() || "overview";
        if (view === "custom-models" && !state.customModelsBusy && !state.customModelsLoading) loadCustomModels();
      }
    });
  }
  try {
    window?.sidecar?.onWorkspaceChange?.(() => {
      if (state.ready) refresh({ fresh: true });
    });
  } catch {}
}

window.addEventListener("hashchange", updateView);
document.addEventListener("visibilitychange", () => {
  if (!state.ready) return;
  if (!document.hidden) refresh({ fresh: true });
  else if (!state.poll) {
    clearTimeout(state.timer);
    state.timer = setTimeout(() => refresh({ fresh: false }), 5000);
  }
});
el("refresh").addEventListener("click", refresh);
el("agent-search").addEventListener("input", renderAgents);
el("agent-filters").addEventListener("click", event => {
  const button = event.target.closest("[data-source]");
  if (!button) return;
  state.source = button.dataset.source;
  for (const filter of filterButtons) filter.setAttribute("aria-pressed", String(filter === button));
  renderAgents();
});
el("project-form").addEventListener("submit", registerProject);
el("review-settings-form").addEventListener("submit", saveReviewSettings);
el("review-settings-form").addEventListener("input", event => {
  state.reviewDirty = true;
  if (event.target.dataset.reviewMode) syncReviewModelControls();
  if (event.target.dataset.councilControl) {
    state.reviewCouncilDirty = true;
    renderCouncilControls({ preserve: true });
  }
  updateReviewModelWarning();
});
el("review-settings-form").addEventListener("change", event => {
  if (event.target.dataset.councilControl) {
    state.reviewDirty = true;
    state.reviewCouncilDirty = true;
    renderCouncilControls({ preserve: true });
  }
});
el("review-council-fill-auto").addEventListener("click", () => {
  state.reviewDirty = true;
  state.reviewCouncilDirty = true;
  state.reviewCouncilManualSeats = computeCouncilPreview(5).map(item => item.id).slice(0, 5);
  el("review-council-selection-manual").checked = true;
  el("review-council-selection-auto3").checked = false;
  el("review-council-selection-auto5").checked = false;
  renderCouncilControls({ preserve: true });
});
el("review-model").addEventListener("change", event => {
  if (event.target.value) el("review-custom-model").value = "";
  state.reviewDirty = true;
  updateReviewModelWarning();
});
el("review-models-refresh").addEventListener("click", refreshReviewModels);
el("muse-browser-form").addEventListener("submit", saveMuseBrowserSettings);
el("muse-browser-form").addEventListener("input", () => {
  state.museBrowserDirty = true;
});
el("muse-browser-refresh").addEventListener("click", () => loadMuseBrowser({ preserveForm: state.museBrowserDirty }));
el("muse-browser-wake").addEventListener("click", wakeMuseBrowser);
el("custom-sync-powertools").addEventListener("click", syncPowertoolsProviders);
el("custom-route-preview").addEventListener("click", previewCustomSplitRoute);
el("custom-provider-test").addEventListener("click", () => testCustomProviderConnection());
el("custom-provider-fetch").addEventListener("click", fetchCustomProviderUpstreamModels);
el("custom-provider-form").addEventListener("submit", submitCustomProvider);
el("custom-split-form").addEventListener("submit", submitCustomSplitPolicy);
el("custom-provider-list").addEventListener("click", handleCustomProviderAction);
el("agent-paths-defaults-form").addEventListener("submit", submitAgentDefaults);
el("agent-paths-form").addEventListener("submit", submitAgentPathEntry);
el("agent-path-diagnose-form").addEventListener("submit", runAgentPathDiagnose);
el("agent-paths-list").addEventListener("click", handleAgentPathAction);
el("reload-upstream-components").addEventListener("click", () => loadUpstreamComponents({ showLoading: true, reportError: true }));
el("upstream-components").addEventListener("click", event => {
  const button = event.target.closest("[data-component-action]");
  if (!button) return;
  runComponentOperation(button, button.dataset.componentAction);
});
el("upstream-components").addEventListener("change", event => {
  const select = event.target.closest("[data-component-policy]");
  if (select) changeComponentPolicy(select);
});

initThemeAndLiveSync();
updateView();
start();

