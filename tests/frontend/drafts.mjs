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
  Object.assign(store.state, { config: { source_channels: [], merge_rules: [] }, section: 'channels', configDirty: false, rawConfigDraft: null });
  for (const key of Object.keys(context.els)) delete context.els[key];
  context.els.configDirtyIndicator = { hidden: true };
  context.els.rawConfigInput = { value: '' };
  context.setCollectFormsCallback(collectForms);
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
