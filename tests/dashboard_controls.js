const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(0, 'utf8');
assert.match(html, /type="checkbox" id="forceConversion"/);
assert.match(html, /<option value="generic" selected>Generic PDF<\/option>/);
assert.ok(!html.includes('id="cacheMode"'));
assert.ok(!html.includes('id="pauseBtn"'));
const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      value: '1', checked: false, disabled: false, style: {}, textContent: '', listeners: {}, children: [],
      addEventListener(event, listener) { this.listeners[event] = listener; },
      appendChild(child) { this.children.push(child); },
      replaceChildren(...children) { this.children = children; },
      showModal() { this.open = true; },
      close() { this.open = false; },
    });
  }
  return elements.get(id);
}
function createElement(tagName) {
  return {
    tagName,
    textContent: '',
    children: [],
    appendChild(child) { this.children.push(child); },
  };
}
const requests = [];
const alerts = [];
let state = {
  running: false,
  status: 'idle',
  logs: [],
  input_tokens: 1300,
  output_tokens: 450,
  model_usage: {
    'gemini-3.5-flash-lite': {
      input_tokens: 1200, cached_input_tokens: 300, output_tokens: 400,
      cache_usage_known: true, pricing_available: true,
      input_cost_usd: 0.00027, cached_input_cost_usd: 0.000009,
      output_cost_usd: 0.001, estimated_cost_usd: 0.001279,
    },
    'custom-model': {
      input_tokens: 100, cached_input_tokens: 0, output_tokens: 50,
      cache_usage_known: false, pricing_available: false,
      input_cost_usd: null, cached_input_cost_usd: null,
      output_cost_usd: null, estimated_cost_usd: null,
    },
  },
};
let failStart = false;
let failStop = false;
const context = vm.createContext({
  document: {getElementById: element, createElement},
  alert: message => alerts.push(message),
  fetch: async (url, options) => {
    if (url === '/api/start') {
      requests.push(JSON.parse(options.body));
      if (failStart) return {ok: false, json: async () => ({error: 'Start failed'})};
      state = {...state, running: true, status: 'translating'};
    }
    if (url === '/api/cancel') {
      requests.push('cancel');
      if (failStop) return {ok: false, json: async () => ({error: 'Stop failed'})};
      state = {...state, status: 'pausing'};
    }
    return {ok: true, json: async () => url === '/api/status' ? state : {ok: true}};
  }
});
const source = html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(source);
vm.runInContext(source.slice(0, source.lastIndexOf('\nfetchCatalog();')), context);
context.fetchCatalog = async () => {};
(async () => {
  await context.pollStatus();
  assert.equal(element('metricInputCost').textContent, 'Up to $0.000279+ USD');
  assert.equal(element('metricOutputCost').textContent, 'Est. $0.001000+ USD');
  element('inputTokenCard').listeners.click();
  assert.equal(element('tokenCostDialog').open, true);
  assert.equal(element('tokenCostRows').children.length, 2);
  assert.equal(Number(element('tokenCostInputTokens').textContent.replace(/[,.]/g, '')), 1300);
  assert.equal(Number(element('tokenCostOutputTokens').textContent.replace(/[,.]/g, '')), 450);
  assert.equal(element('tokenCostCachedTokens').textContent, 'Not recorded');
  assert.equal(element('tokenCostCachedUsd').textContent, 'Not recorded');
  assert.equal(element('tokenCostTotalUsd').textContent, '$0.001279*+');
  element('closeTokenCostDialog').listeners.click();
  assert.equal(element('tokenCostDialog').open, false);
  assert.equal(element('startBtn').textContent, 'Start Conversion');
  element('promptStyleSelect').value = 'adventures-in-middle-earth';
  await context.toggleConversion();
  assert.equal(requests[0].cache_mode, 'resume');
  assert.equal(requests[0].prompt_style, 'adventures-in-middle-earth');
  assert.equal(element('startBtn').textContent, 'Stop Conversion');
  assert.equal(element('startBtn').disabled, false);
  assert.equal(element('forceConversion').disabled, true);
  await context.startConversion();
  assert.equal(requests.length, 1);
  failStop = true;
  await context.toggleConversion();
  assert.equal(element('formNotice').textContent, 'Stop failed');
  assert.equal(element('startBtn').disabled, false);
  failStop = false;
  await context.toggleConversion();
  assert.equal(requests.at(-1), 'cancel');
  assert.equal(element('startBtn').textContent, 'Stopping...');
  assert.equal(element('startBtn').disabled, true);
  state = {...state, running: false, status: 'paused_user'};
  await context.pollStatus();
  assert.equal(element('startBtn').textContent, 'Start Conversion');
  assert.equal(element('forceConversion').disabled, false);
  element('forceConversion').checked = true;
  await context.toggleConversion();
  assert.equal(requests.at(-1).cache_mode, 'force');
  state = {...state, running: false, status: 'completed'};
  await context.pollStatus();
  failStart = true;
  await context.toggleConversion();
  assert.equal(element('formNotice').textContent, 'Start failed');
  assert.equal(element('startBtn').disabled, false);
  assert.equal(element('startBtn').textContent, 'Start Conversion');
})().catch(error => { console.error(error); process.exitCode = 1; });