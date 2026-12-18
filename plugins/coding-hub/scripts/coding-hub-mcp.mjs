import { execFile } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const moduleFile = fileURLToPath(import.meta.url);
const routerRelativePath = path.join('skills', 'task-model-routing', 'scripts', 'model-router.py');
const windows = process.platform === 'win32';
const protocols = ['openai', 'openai-responses', 'anthropic', 'gemini'];
const pools = ['auto', 'custom', 'local', 'local-gateway', 'host-native'];
const executePools = ['auto', 'custom', 'local', 'local-gateway'];
const roles = ['manager', 'team_leader', 'coding_implementer', 'coding_investigator', 'coding_reviewer', 'fast_worker', 'visual_planner'];
const rolePattern = /^[a-z0-9_,-]{1,120}$/;
const providerIdPattern = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const envNamePattern = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const safeModelPattern = /^[A-Za-z0-9._:/-]{1,120}$/;
const taskIdPattern = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/;

// Only messages constructed here, never child stderr or arbitrary exception text,
// are suitable for returning to a client.
class PublicError extends Error {}

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isFile(filename) {
  try {
    return fs.statSync(filename).isFile();
  } catch {
    return false;
  }
}

function isDir(dirname) {
  try {
    return fs.statSync(dirname).isDirectory();
  } catch {
    return false;
  }
}

function resolveProjectDir(rawProject) {
  if (typeof rawProject === 'string' && rawProject.trim()) {
    const resolved = path.resolve(rawProject.trim());
    if (!isDir(resolved)) throw new PublicError('Target project directory does not exist.');
    return resolved;
  }
  const cwd = process.cwd();
  if (isDir(cwd)) return cwd;
  return resolveHubRoot();
}

export function resolvePluginRoot() {
  return path.dirname(path.dirname(moduleFile));
}

export function resolveHubRoot() {
  const pluginRoot = resolvePluginRoot();
  const valid = root => isFile(path.join(root, routerRelativePath));
  if (process.env.CODING_HUB_ROOT) {
    const root = path.resolve(process.env.CODING_HUB_ROOT);
    if (valid(root)) return root;
  }
  try {
    const location = JSON.parse(fs.readFileSync(path.join(pluginRoot, 'hub-location.json'), 'utf8'));
    if (typeof location?.hubRoot === 'string' && location.hubRoot.trim()) {
      const root = path.resolve(pluginRoot, location.hubRoot);
      if (valid(root)) return root;
    }
  } catch {
    // Missing, malformed, or unreadable optional location file: try the checkout.
  }
  const root = path.resolve(pluginRoot, '../..');
  if (valid(root)) return root;
  throw new PublicError('Model router not found. Set CODING_HUB_ROOT to the hub directory.');
}

function inWindowsApps(filename) {
  return windows && filename.split(/[\\/]/).some(part => part.toLowerCase() === 'windowsapps');
}

function findExecutable(name) {
  const explicitPath = path.basename(name) !== name;
  const dirs = explicitPath ? [path.dirname(path.resolve(name))] : (process.env.PATH ?? '')
    .split(path.delimiter)
    .map(dir => windows ? dir.replace(/^"(.*)"$/, '$1') : dir)
    .filter(dir => path.isAbsolute(dir)); // Never implicitly search the current directory.
  let base = path.basename(name);
  if (windows) {
    if (!path.extname(base)) base += '.exe';
    if (path.extname(base).toLowerCase() !== '.exe') return null;
  }
  for (const dir of dirs) {
    const filename = path.join(dir, base);
    if (inWindowsApps(filename) || !isFile(filename)) continue;
    try {
      if (inWindowsApps(fs.realpathSync(filename))) continue;
      fs.accessSync(filename, windows ? fs.constants.F_OK : fs.constants.X_OK);
      return filename;
    } catch {
      // Not executable or disappeared during discovery.
    }
  }
  return null;
}

export function resolvePython() {
  const override = process.env.CODING_HUB_PYTHON;
  const candidates = override ? [override] : windows ? ['python', 'py'] : ['python3', 'python'];
  for (const candidate of candidates) {
    const name = windows && /^py(?:\.exe)?\s+-3$/i.test(candidate) ? 'py' : candidate;
    const command = findExecutable(name);
    if (command) {
      const args = windows && /^py\.exe$/i.test(path.basename(command)) ? ['-3'] : [];
      return { command, args };
    }
  }
  throw new PublicError(override ? 'CODING_HUB_PYTHON is not a usable executable.' : 'Python not found. Set CODING_HUB_PYTHON to a Python 3 executable.');
}

const objectSchema = (properties = {}, required = undefined) => ({
  type: 'object',
  properties,
  additionalProperties: false,
  ...(required ? { required } : {}),
});
const mapSchema = valueSchema => ({ type: 'object', additionalProperties: valueSchema });
const stringArraySchema = itemPattern => ({ type: 'array', items: { type: 'string', pattern: itemPattern.source } });
const poolSchema = { type: 'string', enum: pools };
const protocolSchema = { type: 'string', enum: protocols };
const booleanSchema = { type: 'boolean' };

export const TOOL_DEFINITIONS = [
  { name: 'coding_hub_custom_models_status', description: '查看本机自定义供应商、Powertools 检测状态以及自定义池/本地自有池真实统计（不包含明文密钥）。', inputSchema: objectSchema() },
  {
    name: 'coding_hub_route', description: '按当前自定义模型配置、实时网关或离线目录预览角色路由；有自定义 API 时默认混合分配，无自定义 API 时默认分配本地模型。',
    inputSchema: objectSchema({ role: { type: 'string', pattern: rolePattern.source }, pool: poolSchema, includeHostNative: booleanSchema, offline: booleanSchema }),
  },
  {
    name: 'coding_hub_execute',
    description: '直接通过任务路由器（model-router.py execute）把分析、编码提案、审查或问答子任务派发给当前路由选中的模型执行（自动读取 custom-models.json 与本机加密凭据库），并向控制中心实时上报子代理与模型活动；仅发送明确非敏感文本。',
    inputSchema: objectSchema({
      role: { type: 'string', enum: roles },
      prompt: { type: 'string', minLength: 1, maxLength: 32000 },
      project: { type: 'string', minLength: 1, maxLength: 500 },
      taskId: { type: 'string', pattern: taskIdPattern.source },
      pool: { type: 'string', enum: executePools },
      maxAttempts: { type: 'integer', minimum: 1, maximum: 6 },
      maxOutputTokens: { type: 'integer', minimum: 64, maximum: 16000 },
      timeout: { type: 'integer', minimum: 5, maximum: 180 },
    }, ['role', 'prompt']),
  },
  { name: 'coding_hub_sync_powertools', description: '将本机 Agy Powertools 中已配置的自定义供应商同步到 custom-models.json（只引用 ID，不落盘明文密钥）。', inputSchema: objectSchema() },
  {
    name: 'coding_hub_set_split_policy', description: '更新双池默认分流池、是否纳入宿主自有模型档位、强制任务路由开关/收紧度（off/light/strict）或按角色指定的目标池。',
    inputSchema: objectSchema({ defaultPool: poolSchema, includeHostNative: booleanSchema, forceRouting: booleanSchema, forceRoutingMode: { type: 'string', enum: ['off', 'light', 'strict'] }, rolePools: objectSchema(Object.fromEntries(roles.map(role => [role, poolSchema]))) }),
  },
  {
    name: 'coding_hub_upsert_provider',
    description: '新增或更新手动自定义供应商与模型映射（禁止传明文密钥，只接收 tokenEnv 环境变量名）。',
    inputSchema: objectSchema({
      id: { type: 'string', pattern: providerIdPattern.source },
      name: { type: 'string', minLength: 1, maxLength: 80 },
      protocol: protocolSchema,
      baseUrl: { type: 'string', minLength: 8, maxLength: 500 },
      tokenEnv: { type: 'string', pattern: envNamePattern.source },
      models: stringArraySchema(safeModelPattern),
      modelMapping: mapSchema({ type: 'string', pattern: safeModelPattern.source }),
      contextWindow: { type: 'integer', minimum: 1024, maximum: 10000000 },
      enabled: booleanSchema,
    }, ['id', 'baseUrl']),
  },
  {
    name: 'coding_hub_toggle_provider',
    description: '启用或停用指定 ID 的自定义供应商（同时适用于手动渠道与 Powertools 同步渠道）。',
    inputSchema: objectSchema({
      id: { type: 'string', pattern: providerIdPattern.source },
      enabled: booleanSchema,
    }, ['id', 'enabled']),
  },
  {
    name: 'coding_hub_remove_provider',
    description: '从 custom-models.json 中删除指定 ID 的自定义供应商。',
    inputSchema: objectSchema({
      id: { type: 'string', pattern: providerIdPattern.source },
    }, ['id']),
  },
];

function validate(value, schema) {
  if (schema.type === 'object') {
    if (!isRecord(value)) throw new PublicError('Expected an argument object.');
    for (const reqKey of schema.required ?? []) {
      if (!Object.hasOwn(value, reqKey)) throw new PublicError(`Missing required argument: ${reqKey}.`);
    }
    if (schema.properties) {
      for (const [key, item] of Object.entries(value)) {
        if (!Object.hasOwn(schema.properties, key)) throw new PublicError('Unknown argument or role key.');
        validate(item, schema.properties[key]);
      }
    } else if (isRecord(schema.additionalProperties)) {
      for (const [key, item] of Object.entries(value)) {
        if (!safeModelPattern.test(key)) throw new PublicError('Invalid model alias key.');
        validate(item, schema.additionalProperties);
      }
    }
  } else if (schema.type === 'array') {
    if (!Array.isArray(value)) throw new PublicError('Expected an array argument.');
    for (const item of value) validate(item, schema.items);
  } else if (schema.type === 'integer') {
    if (!Number.isInteger(value)) throw new PublicError('Expected an integer argument.');
    if (schema.minimum !== undefined && value < schema.minimum) throw new PublicError('Integer below minimum.');
    if (schema.maximum !== undefined && value > schema.maximum) throw new PublicError('Integer above maximum.');
  } else if (typeof value !== schema.type) {
    throw new PublicError(`Expected a ${schema.type} argument.`);
  } else if (schema.enum && !schema.enum.includes(value)) {
    throw new PublicError('Invalid enum selection.');
  } else if (schema.pattern && !new RegExp(schema.pattern).test(value)) {
    throw new PublicError('Argument format is invalid.');
  } else if (schema.minLength !== undefined && value.length < schema.minLength) {
    throw new PublicError('Argument string is too short.');
  } else if (schema.maxLength !== undefined && value.length > schema.maxLength) {
    throw new PublicError('Argument string is too long.');
  }
}

function routerArgs(name, args) {
  switch (name) {
    case 'coding_hub_custom_models_status': return ['custom-models', 'status'];
    case 'coding_hub_sync_powertools': return ['custom-models', 'sync-powertools'];
    case 'coding_hub_route': {
      const flags = ['route', args.offline ? '--offline' : '--dry-run', '--models-timeout', '5'];
      if (args.role !== undefined) {
        if (args.role.startsWith('-')) flags.push(`--role=${args.role}`);
        else flags.push('--role', args.role);
      }
      if (args.pool !== undefined) flags.push('--pool', args.pool);
      if (args.includeHostNative) flags.push('--include-host-native');
      return flags;
    }
    case 'coding_hub_execute': {
      const projectDir = resolveProjectDir(args.project);
      const taskId = args.taskId ?? `mcp_${args.role}_${Date.now().toString(36)}`;
      const flags = ['execute', '--role', args.role, '--prompt', args.prompt, '--project', projectDir, '--task-id', taskId];
      if (args.pool !== undefined) flags.push('--pool', args.pool);
      if (args.maxAttempts !== undefined) flags.push('--max-attempts', String(args.maxAttempts));
      if (args.maxOutputTokens !== undefined) flags.push('--max-output-tokens', String(args.maxOutputTokens));
      if (args.timeout !== undefined) flags.push('--timeout', String(args.timeout));
      return flags;
    }
    case 'coding_hub_set_split_policy': {
      const flags = ['custom-models', 'set-split'];
      if (args.defaultPool !== undefined) flags.push('--default-pool', args.defaultPool);
      if (args.includeHostNative !== undefined) flags.push('--include-host-native', args.includeHostNative ? 'true' : 'false');
      if (args.forceRouting !== undefined) flags.push('--force-routing', args.forceRouting ? 'true' : 'false');
      if (args.forceRoutingMode !== undefined) flags.push('--force-routing-mode', args.forceRoutingMode);
      for (const [role, pool] of Object.entries(args.rolePools ?? {})) flags.push('--role-pool', `${role}=${pool}`);
      return flags;
    }
    case 'coding_hub_upsert_provider': {
      const modelsList = args.models ?? [];
      const mappingEntries = Object.entries(args.modelMapping ?? {});
      if (!modelsList.length && !mappingEntries.length) {
        throw new PublicError('At least one model in models or one entry in modelMapping is required.');
      }
      const flags = [
        'custom-models', 'add-provider',
        '--id', args.id,
        '--name', args.name ?? args.id,
        '--protocol', args.protocol ?? 'openai',
        '--base-url', args.baseUrl,
        '--models', modelsList.join(','),
      ];
      if (args.tokenEnv !== undefined) flags.push('--token-env', args.tokenEnv);
      for (const [alias, target] of mappingEntries) flags.push('--mapping', `${alias}=${target}`);
      if (args.contextWindow !== undefined) flags.push('--context-window', String(args.contextWindow));
      if (args.enabled === false) flags.push('--disabled');
      return flags;
    }
    case 'coding_hub_toggle_provider':
      return ['custom-models', 'toggle-provider', '--id', args.id, '--enabled', args.enabled ? 'true' : 'false'];
    case 'coding_hub_remove_provider':
      return ['custom-models', 'remove-provider', '--id', args.id];
    default: throw new PublicError('Unknown tool.');
  }
}

function toolResult(text, isError, parsed) {
  const result = { content: [{ type: 'text', text }], isError };
  if (isRecord(parsed)) result.structuredContent = parsed;
  return result;
}

async function callTool(name, args) {
  try {
    const tool = TOOL_DEFINITIONS.find(def => def.name === name);
    if (!tool) throw new PublicError('Unknown tool.');
    validate(args, tool.inputSchema);
    const flags = routerArgs(name, args);
    const cwd = resolveHubRoot();
    const python = resolvePython();
    const argv = [...python.args, '-B', path.join(cwd, routerRelativePath), ...flags];
    const execTimeoutMs = name === 'coding_hub_execute' ? Math.min(200000, ((args.timeout ?? 60) * 1000) + 15000) : 25000;
    const { error, stdout } = await new Promise(resolve => {
      const child = execFile(python.command, argv, {
        cwd, shell: false, windowsHide: true, encoding: 'utf8', timeout: execTimeoutMs, maxBuffer: 4 * 1024 * 1024,
      }, (error, stdout) => resolve({ error, stdout }));
      child.stdin?.end();
    });
    const route = name === 'coding_hub_route';
    const execute = name === 'coding_hub_execute';
    const text = stdout.trim();
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      if (route) throw new PublicError('Model router did not return valid route JSON.');
    }
    if (error) {
      if (error.killed || error.signal) throw new PublicError('Model router timed out or was terminated.');
      if (execute && isRecord(parsed)) {
        return toolResult(text, parsed.status !== 'succeeded', parsed);
      }
      if (!(route && error.code === 2)) {
        throw new PublicError(Number.isInteger(error.code) ? `Model router exited with code ${error.code}.` : 'Unable to execute the model router or capture its output.');
      }
    }
    return toolResult(text, false, parsed);
  } catch (error) {
    return toolResult(error instanceof PublicError ? error.message : 'Tool execution failed.', true);
  }
}

const rpcError = (id, code, message) => ({ jsonrpc: '2.0', id, error: { code, message } });

export async function handleRpcMessage(msg) {
  if (!isRecord(msg) || msg.jsonrpc !== '2.0' || typeof msg.method !== 'string') return rpcError(null, -32600, 'Invalid Request');
  if (!Object.hasOwn(msg, 'id')) return null;
  const { id, params } = msg;
  if (id !== null && typeof id !== 'string' && !Number.isFinite(id)) return rpcError(null, -32600, 'Invalid request id');
  if (params !== undefined && !isRecord(params)) return rpcError(id, -32602, 'Invalid params');
  let result;
  switch (msg.method) {
    case 'initialize':
      result = { protocolVersion: '2024-11-05', capabilities: { tools: {} }, serverInfo: { name: 'coding-hub-mcp', version: '0.8.1' } };
      break;
    case 'ping': result = {}; break;
    case 'tools/list': result = { tools: TOOL_DEFINITIONS }; break;
    case 'tools/call':
      if (typeof params?.name !== 'string') return rpcError(id, -32602, 'Expected a tool name');
      result = await callTool(params.name, params.arguments === undefined ? {} : params.arguments);
      break;
    default: return rpcError(id, -32601, 'Method not found');
  }
  return { jsonrpc: '2.0', id, result };
}

function writeMessage(value) {
  return new Promise((resolve, reject) => {
    process.stdout.write(JSON.stringify(value) + '\n', err => err ? reject(err) : resolve());
  });
}

async function main() {
  if (process.argv.slice(2).includes('--self-test')) {
    await writeMessage({ ok: true, hubRoot: resolveHubRoot(), tools: TOOL_DEFINITIONS.map(tool => tool.name) });
    return;
  }
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity, terminal: false });
  for await (const line of lines) {
    if (!line.trim()) continue;
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      await writeMessage(rpcError(null, -32700, 'Parse error'));
      continue;
    }
    const response = await handleRpcMessage(msg);
    if (response !== null) await writeMessage(response);
  }
}

if (process.argv[1] && isFile(process.argv[1]) && fs.realpathSync(process.argv[1]) === fs.realpathSync(moduleFile)) {
  try {
    await main();
  } catch (error) {
    console.error(error instanceof PublicError ? error.message : 'MCP server failed.');
    process.exitCode = 1;
  }
}
