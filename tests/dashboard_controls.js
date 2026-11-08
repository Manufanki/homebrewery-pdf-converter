const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(0, 'utf8');
assert.match(html, /type="checkbox" id="forceConversion"/);
assert.ok(!html.includes('id="cacheMode"'));
assert.ok(!html.includes('id="pauseBtn"'));
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {value: '1', checked: false, disabled: false, style: {}, textContent: '', addEventListener() {}});
  return elements.get(id);
}
const requests = [];
const alerts = [];
let state = {running: false, status: 'idle', logs: []};
let failStart = false;
let failStop = false;
const context = vm.createContext({
  document: {getElementById: element},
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
  assert.equal(element('startBtn').textContent, 'Start Conversion');
  await context.toggleConversion();
  assert.equal(requests[0].cache_mode, 'resume');
  assert.equal(element('startBtn').textContent, 'Stop Conversion');
  assert.equal(element('startBtn').disabled, false);
  assert.equal(element('forceConversion').disabled, true);
  await context.startConversion();
  assert.equal(requests.length, 1);
  failStop = true;
  await context.toggleConversion();
  assert.equal(alerts.pop(), 'Stop failed');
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
  assert.equal(alerts.pop(), 'Start failed');
  assert.equal(element('startBtn').disabled, false);
  assert.equal(element('startBtn').textContent, 'Start Conversion');
})().catch(error => { console.error(error); process.exitCode = 1; });