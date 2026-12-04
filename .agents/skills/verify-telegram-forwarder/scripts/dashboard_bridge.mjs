import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import vm from 'node:vm';

// Inputs are the actual loopback HTTP responses and an unmodified asset copy.
const script = await readFile(process.env.MOCK_BRIDGE_SCRIPT, 'utf8');
const responses = JSON.parse(await readFile(process.env.MOCK_BRIDGE_RESPONSES, 'utf8'));
const token = 'sa04-mock-only-token';
const writesDisabled = 'Writes disabled in mock Dashboard bridge';

async function checkBridge(source, mutate = () => {}) {
  const parsed = new vm.Script(source, { filename: 'served-mock-bridge.js' });
  const requests = [];
  const browser = {
    location: { pathname: '/__mock__/dashboard/' },
    setTimeout,
    clearTimeout,
    localStorage: { getItem: () => null },
  };
  const mockFetch = async (path, options) => {
    assert.ok(Object.hasOwn(responses, path), `unexpected mock request path: ${path}`);
    assert.deepEqual(JSON.parse(JSON.stringify(options)), { headers: { 'X-Admin-Token': token } });
    requests.push(path);
    return { json: async () => structuredClone(responses[path]) };
  };
  const context = vm.createContext({ window: browser, fetch: mockFetch });
  parsed.runInContext(context, { timeout: 1000 });
  const sdk = browser.AstrBotPluginPage;
  assert.ok(sdk, 'mock host SDK was not installed');
  for (const method of ['ready', 'apiGet', 'apiPost']) assert.equal(typeof sdk[method], 'function');
  mutate(sdk);
  await sdk.ready();

  let readyCalls = 0;
  let readyResolved = false;
  const endpoints = [];
  const originalReady = sdk.ready.bind(sdk);
  sdk.ready = async () => {
    readyCalls++;
    readyResolved = false;
    await originalReady();
    readyResolved = true;
  };
  for (const method of ['apiGet', 'apiPost']) {
    const original = sdk[method].bind(sdk);
    sdk[method] = async (endpoint, body) => {
      assert.equal(readyResolved, true, 'adapter did not await ready');
      readyResolved = false;
      endpoints.push([method, endpoint]);
      return original(endpoint, body);
    };
  }

  // The fixture runs browser modules; it cannot print the checker's receipt or
  // exit its host process. This is a bounded test context, not a security sandbox.
  const adapterContext = vm.createContext({
    window: browser,
    setTimeout,
    clearTimeout,
    fetch: () => { throw new Error('adapter used standalone fetch'); },
    console: Object.freeze({ log() {}, info() {}, warn() {}, error() {} }),
  }, { codeGeneration: { strings: false, wasm: false } });
  const apiUrl = pathToFileURL(process.env.MOCK_DASHBOARD_API);
  const modules = new Map();
  for (const name of ['api.js', 'store.js', 'utils.js']) {
    const source = await readFile(new URL(name, apiUrl), 'utf8');
    modules.set(`./${name}`, new vm.SourceTextModule(source, {
      context: adapterContext, identifier: `generated-adapter/${name}`,
    }));
  }
  const apiModule = modules.get('./api.js');
  await apiModule.link(specifier => {
    assert.ok(['./store.js', './utils.js'].includes(specifier), `unsupported adapter import: ${specifier}`);
    return modules.get(specifier);
  });
  await apiModule.evaluate({ timeout: 1000 });
  const { apiRequest, isDashboardPage } = apiModule.namespace;
  assert.equal(isDashboardPage(), true, 'adapter did not select the mock host SDK');

  for (const [input, endpoint, path] of [
    ['/api/status', 'page/status', '/api/status'],
    ['status', 'page/status', '/api/status'],
    ['page/status', 'page/status', '/api/status'],
    ['/page/status', 'page/status', '/api/status'],
    ['/api/config', 'page/config', '/api/config'],
    ['/api/login/status', 'page/login/status', '/api/login/status'],
  ]) {
    requests.length = 0;
    const data = await apiRequest(input);
    assert.deepEqual(JSON.parse(JSON.stringify(data)), responses[path].data);
    assert.deepEqual(requests, [path]);
    assert.deepEqual(endpoints.at(-1), ['apiGet', endpoint]);
  }
  requests.length = 0;
  const dashboard = await apiRequest('/api/dashboard');
  assert.deepEqual(JSON.parse(JSON.stringify(dashboard)), {
    status: responses['/api/status'].data,
    config: responses['/api/config'].data.config,
    qqGroups: {},
    tgChannels: {},
  });
  assert.deepEqual(requests, ['/api/status', '/api/config']);
  assert.deepEqual(endpoints.at(-1), ['apiGet', 'page/dashboard']);
  requests.length = 0;
  await assert.rejects(apiRequest('/api/config', 'POST', { synthetic: true }), { message: writesDisabled });
  assert.deepEqual(requests, [], 'mock POST made an HTTP request');
  assert.deepEqual(endpoints.at(-1), ['apiPost', 'page/config']);
  assert.equal(readyCalls, 8);
}
// A broken served script must fail the positive check, before negative controls.
await checkBridge(script);
console.log('served script parsed; mock SDK ready and generated adapter paths passed');
await assert.rejects(checkBridge(script + '\n)'), SyntaxError);
await assert.rejects(checkBridge('window.AstrBotPluginPage = null;'), /mock host SDK was not installed/);
await assert.rejects(checkBridge(script, sdk => { sdk.apiGet = () => ({ ok: true, data: {} }); }));
await assert.rejects(checkBridge(script, sdk => { sdk.apiPost = () => ({ ok: true, data: {} }); }));
console.log('negative controls rejected invalid syntax, missing SDK, wrong GET data and enabled writes');
console.log(JSON.stringify({ check: 'served-bridge-adapter', complete: true }));
