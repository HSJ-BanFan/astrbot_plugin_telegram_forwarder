import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';

let channels = [];
let statusDots = [];
const elements = new Map();
const events = new Map();
globalThis.window = { setTimeout, clearTimeout, location: { pathname: '/', hostname: '127.0.0.1' } };
globalThis.document = {
  readyState: 'loading',
  addEventListener(type, callback) { events.set(type, callback); },
  getElementById(id) { return elements.get(id) || null; },
  querySelector() { return null; },
  querySelectorAll(selector) {
    if (selector === '.channel-card[data-channel-index]') return channels;
    if (selector.includes('.status-dot')) return statusDots;
    return [];
  },
  body: { classList: { remove() {} } },
};
const root = process.env.MERGE_ASSETS;
const { store } = await import(root + '/js/store.js');
const context = await import(root + '/js/context.js');
const app = await import(root + '/app.js');
const { collectForms, setSection } = app;
const bindDraftEvents = () => app.bindDraftEvents();
const saveRawConfig = () => app.saveRawConfig();
const { renderRawConfig } = await import(root + '/js/ui_config.js');
const { initOverview } = await import(root + '/js/ui_overview.js');

function channelCard(index, username, limit = '10') {
  return {
    dataset: { channelIndex: String(index) },
    querySelector(selector) {
      if (selector.includes('="channel_username"')) return { value: username };
      if (selector.includes('="msg_limit"')) return { value: limit };
      return null;
    },
  };
}

beforeEach(() => {
  channels = [];
  statusDots = [];
  elements.clear();
  events.clear();
  store.listeners = [];
  Object.assign(store.state, { config: { source_channels: [], merge_rules: [] }, section: 'channels', configDirty: false, configRevision: 0, rawConfigRevision: 0, rawConfigDraft: null });
  for (const key of Object.keys(context.els)) delete context.els[key];
  context.els.configDirtyIndicator = { hidden: true };
  context.els.rawConfigInput = { value: '' };
  context.setCollectFormsCallback(collectForms);
  context.setRenderAllCallback(app.renderAll);
});

test('collecting navigation drafts retains empty and partial channel cards', () => {
  channels = [channelCard(0, 'example'), channelCard(1, '', '23'), channelCard(2, '')];
  collectForms({ validate: false });
  assert.deepEqual(store.state.config.source_channels.map(c => [c.channel_username, c.msg_limit]), [['example', 10], ['', 23], ['', 10]]);
});

test('navigation collects forms before notifying section observers and never writes', () => {
  channels = [channelCard(0, '@latest')];
  const writes = [];
  globalThis.fetch = async (...args) => { writes.push(args); throw new Error('Unexpected write'); };
  let seen;
  store.subscribe(state => { if (state.section === 'advanced') seen = state.config.source_channels[0]?.channel_username; });
  setSection('advanced');
  assert.equal(seen, 'latest');
  assert.equal(JSON.parse(context.els.rawConfigInput.value).source_channels[0].channel_username, 'latest');
  assert.deepEqual(writes, []);
});

test('merge entry refreshes suggestions without replacing a partial rule card', () => {
  const datalist = { innerHTML: '' };
  elements.set('mergeSourceChannels', datalist);
  const partialCard = { value: ' unfinished ' };
  context.els.mergeRuleList = { partialCard, querySelector() { return null; } };
  channels = [channelCard(0, 'fresh')];
  setSection('merge');
  assert.match(datalist.innerHTML, /value="fresh"/);
  assert.equal(context.els.mergeRuleList.partialCard, partialCard);
  assert.equal(partialCard.value, ' unfinished ');
});

test('raw JSON text including invalid input survives navigation and config rendering', () => {
  bindDraftEvents();
  const input = context.els.rawConfigInput;
  input.value = '{ "unfinished": ';
  events.get('input')({ target: input });
  store.state.section = 'advanced';
  setSection('channels');
  setSection('advanced');
  renderRawConfig();
  assert.equal(input.value, '{ "unfinished": ');
  assert.equal(context.els.configDirtyIndicator.hidden, false);
});

test('editing a form marks dirty immediately; tab switches do not clear it', () => {
  bindDraftEvents();
  events.get('input')({ target: { closest(selector) { return selector === '.section' ? { id: 'section-channels' } : null; } } });
  assert.equal(context.els.configDirtyIndicator.hidden, false);
  setSection('global');
  assert.equal(context.els.configDirtyIndicator.hidden, false);
});

test('failed form saves stay dirty and successful saves clear the indicator', async () => {
  context.markConfigDirty();
  globalThis.fetch = async () => ({ status: 500, ok: false, json: async () => ({ message: 'synthetic failure' }) });
  await assert.rejects(context.saveConfig(), /synthetic failure/);
  assert.equal(context.els.configDirtyIndicator.hidden, false);
  globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({ data: { config: store.state.config } }) });
  await context.saveConfig();
  assert.equal(context.els.configDirtyIndicator.hidden, true);
});

test('JSON save failure retains text and dirty marker; success clears both', async () => {
  store.state.rawConfigDraft = '{"source_channels":[],"merge_rules":[]}';
  context.els.rawConfigInput.value = store.state.rawConfigDraft;
  context.markConfigDirty();
  globalThis.fetch = async () => ({ status: 500, ok: false, json: async () => ({ message: 'synthetic failure' }) });
  await assert.rejects(saveRawConfig(), /synthetic failure/);
  assert.equal(context.els.configDirtyIndicator.hidden, false);
  assert.equal(store.state.rawConfigDraft, context.els.rawConfigInput.value);
  globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({ data: { config: { source_channels: [], merge_rules: [] } } }) });
  await saveRawConfig();
  assert.equal(context.els.configDirtyIndicator.hidden, true);
  assert.equal(store.state.rawConfigDraft, null);
});

test('cold-start status rendering never animates missing targets or restarts on section updates', () => {
  const calls = [];
  window.gsap = { killTweensOf() {}, to(targets) { calls.push(targets); } };
  store.state.status = { telegram: { authorized: false }, scheduler: { running: false } };
  initOverview();
  store.updateState({ status: { ...store.state.status } });
  assert.deepEqual(calls, []);
  store.updateState({ section: 'merge' });
  assert.deepEqual(calls, []);
  statusDots = [{}, {}];
  store.updateState({ status: { telegram: { authorized: true }, scheduler: { running: true } } });
  assert.equal(calls.length, 1);
  assert.equal(calls[0], statusDots);
  store.updateState({ section: 'channels' });
  store.updateState({ configDirty: true });
  assert.equal(calls.length, 1);
  delete window.gsap;
});

test('saving forms does not discard a separately edited JSON draft', async () => {
  store.state.rawConfigDraft = '{ "still editing": ';
  globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({ data: { config: store.state.config } }) });
  await context.saveConfig();
  renderRawConfig();
  assert.equal(context.els.rawConfigInput.value, '{ "still editing": ');
  assert.equal(context.els.configDirtyIndicator.hidden, false);
});

function deferredSave() {
  let resolve;
  let submitted;
  const pending = new Promise(done => { resolve = done; });
  globalThis.fetch = async (url, options = {}) => {
    if (options.method === 'POST') {
      submitted = JSON.parse(options.body).config;
      return pending;
    }
    return response({ config: submitted, status: {}, qqGroups: {}, tgChannels: {} });
  };
  return {
    get submitted() { return submitted; },
    finish(ok) { resolve(response(ok ? { config: submitted } : {}, ok)); },
  };
}

function response(data, ok = true) {
  return { status: ok ? 200 : 500, ok, json: async () => ok ? { data } : { message: 'synthetic failure' } };
}

for (const raw of [false, true]) {
  for (const ok of [false, true]) {
    test(`${raw ? 'JSON' : 'form'} ${ok ? 'successful' : 'failed'} pending save preserves newer form DOM and raw text`, async () => {
      bindDraftEvents();
      channels = [channelCard(0, 'submitted')];
      context.markConfigDirty();
      const input = context.els.rawConfigInput;
      input.value = '{"source_channels":[{"channel_username":"submitted"}],"merge_rules":[]}';
      events.get('input')({ target: input });
      const request = deferredSave();
      const save = raw ? saveRawConfig() : context.saveConfig();
      assert.equal(request.submitted.source_channels[0].channel_username, 'submitted');
      const newerCard = channelCard(0, 'newer', '23');
      channels = [newerCard, channelCard(1, '', '27')];
      context.markConfigDirty();
      input.value = '{ "newer unfinished": ';
      events.get('input')({ target: input });
      // A redraw would detach these cards, even if their collected values survived.
      context.els.channelList = { set innerHTML(_) { channels = []; }, querySelectorAll() { return []; } };
      request.finish(ok);
      if (ok) await save;
      else await assert.rejects(save, /synthetic failure/);
      await context.loadAll();
      assert.equal(channels[0], newerCard);
      collectForms({ validate: false });
      assert.deepEqual(store.state.config.source_channels.map(c => [c.channel_username, c.msg_limit]), [['newer', 23], ['', 27]]);
      assert.equal(input.value, '{ "newer unfinished": ');
      assert.equal(store.state.rawConfigDraft, input.value);
      assert.equal(store.state.configDirty, true);
      assert.equal(context.els.configDirtyIndicator.hidden, false);
      assert.equal(request.submitted.source_channels[0].channel_username, 'submitted');
    });
  }
}

test('withAction refresh preserves an edit made after POST succeeds while GET is pending', async () => {
  channels = [channelCard(0, 'submitted')];
  context.markConfigDirty();
  let finishRefresh;
  const pending = new Promise(resolve => { finishRefresh = resolve; });
  let refreshing;
  const started = new Promise(resolve => { refreshing = resolve; });
  globalThis.fetch = async (url, options = {}) => {
    if (options.method === 'POST') return response({ config: { source_channels: [], merge_rules: [] } });
    if (url.endsWith('/api/config')) { refreshing(); return pending; }
    return response({});
  };
  const action = context.withAction(() => context.saveConfig(), 'Saved');
  await started;
  channels = [channelCard(0, 'during-refresh')];
  context.markConfigDirty();
  finishRefresh(response({ config: { source_channels: [], merge_rules: [] } }));
  await action;
  assert.equal(store.state.config.source_channels[0].channel_username, 'during-refresh');
  assert.equal(store.state.configDirty, true);
});

test('explicit save omits empty cards while navigation keeps them', async () => {
  channels = [channelCard(0, ''), channelCard(1, 'valid')];
  const request = deferredSave();
  const save = context.saveConfig();
  assert.deepEqual(request.submitted.source_channels.map(c => c.channel_username), ['valid']);
  request.finish(true);
  await save;
  assert.equal(context.els.configDirtyIndicator.hidden, true);
});

test('raw-only edits during a JSON save survive a full render and refresh', async () => {
  bindDraftEvents();
  const input = context.els.rawConfigInput;
  input.value = '{"source_channels":[],"merge_rules":[]}';
  events.get('input')({ target: input });
  const request = deferredSave();
  const save = saveRawConfig();
  input.value = '{ "later": ';
  events.get('input')({ target: input });
  request.finish(true);
  await save;
  await context.loadAll();
  assert.equal(input.value, '{ "later": ');
  assert.equal(context.els.configDirtyIndicator.hidden, false);
});

test('actual QQ/TG selector handlers bubble mutations to document dirty tracking', async () => {
  const { renderQQTargetSelector, renderTGChannelSelector } = await import(root + '/js/ui_selector.js');
  bindDraftEvents();
  class Input extends EventTarget {
    value = '';
    closest() { return { id: 'section-targets' }; }
    matches() { return false; }
    dispatchEvent(event) {
      super.dispatchEvent(event);
      if (event.bubbles) events.get(event.type)?.({ target: this });
      return true;
    }
  }
  function selectorRoot() {
    const controls = new Map();
    const manual = { value: '12345', addEventListener() {} };
    return {
      dataset: {},
      set innerHTML(html) {
        controls.clear();
        for (const match of html.matchAll(/(data-(?:qq-group|remove-target|add-manual-qq-target|tg-channel|clear-tg-target))(?:="([^"]*)")?/g)) {
          const key = match[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
          controls.set(`[${match[1]}]`, { dataset: { [key]: match[2] }, addEventListener(type, fn) { this[type] = fn; } });
        }
      },
      querySelector(selector) { return selector === '[data-manual-qq-target]' ? manual : controls.get(selector) || null; },
      querySelectorAll(selector) { return controls.has(selector) ? [controls.get(selector)] : []; },
    };
  }
  store.state.qqGroups = [{ group_id: '67890', group_name: 'Synthetic' }];
  store.state.tgChannels = [{ channel_ref: 'synthetic', title: 'Synthetic' }];
  const input = new Input();
  const qq = selectorRoot();
  const tg = selectorRoot();
  for (const [render, selector, ui] of [
    [renderQQTargetSelector, '[data-qq-group]', qq],
    [renderQQTargetSelector, '[data-remove-target]', qq],
    [renderQQTargetSelector, '[data-add-manual-qq-target]', qq],
    [renderTGChannelSelector, '[data-tg-channel]', tg],
    [renderTGChannelSelector, '[data-clear-tg-target]', tg],
  ]) {
    store.state.configDirty = false;
    render({ root: ui, manualInput: input });
    const button = ui.querySelector(selector);
    assert.ok(button, selector);
    button.click();
    assert.equal(store.state.configDirty, true, selector);
    assert.equal(context.els.configDirtyIndicator.hidden, false, selector);
  }
});

for (const importConfig of [false, true]) {
  for (const newer of [false, true]) {
    test(`${importConfig ? 'import' : 'explicit refresh'} discards prior drafts but preserves ${newer ? 'newer pending' : 'no new'} edits`, async () => {
      bindDraftEvents();
      channels = [channelCard(0, 'old')];
      context.markConfigDirty();
      context.els.rawConfigInput.value = '{ old';
      events.get('input')({ target: context.els.rawConfigInput });
      const revisions = context.captureDraftRevisions();
      let finish;
      const pending = new Promise(resolve => { finish = resolve; });
      const serverConfig = { source_channels: [{ channel_username: 'server' }], merge_rules: [] };
      globalThis.fetch = async (url, options = {}) => {
        if (importConfig ? options.method === 'POST' : url.endsWith('/api/config')) return pending;
        return response({ config: serverConfig });
      };
      const action = importConfig ? app.importConfigPayload({ config: serverConfig }) : context.loadAll({ force: true }, revisions);
      if (newer) {
        channels = [channelCard(0, 'newer')];
        context.markConfigDirty();
        context.els.rawConfigInput.value = '{ newer';
        events.get('input')({ target: context.els.rawConfigInput });
      }
      finish(response({ config: serverConfig }));
      await action;
      assert.equal(store.state.configDirty, newer);
      assert.equal(context.els.configDirtyIndicator.hidden, !newer);
      assert.equal(store.state.rawConfigDraft, newer ? '{ newer' : null);
      assert.equal(store.state.config.source_channels[0].channel_username, newer ? 'newer' : 'server');
    });
  }
}
