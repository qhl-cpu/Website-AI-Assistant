const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../simple_frontend.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const key = 'vl_ai_conversation_state_v2';
const oldHistory = [
  {role: 'user', content: 'What is the Aurora welcome code?'},
  {role: 'assistant', content: 'MAPLE-4827'},
];
const flush = () => new Promise(resolve => setImmediate(resolve));

// Exercise the real widget's event handlers with browser storage and HTTP
// responses in memory. These checks make no external calls or model requests.
async function widget(savedVersion = 'v1') {
  class Element {
    constructor() {
      this.children = [];
      this.handlers = {};
      this.value = '';
      this.textContent = '';
      this.classList = {add() {}, remove() {}};
    }
    set innerHTML(value) { this.children = []; this.textContent = value; }
    appendChild(child) { child.parent = this; this.children.push(child); return child; }
    addEventListener(name, handler) { this.handlers[name] = handler; }
    setAttribute() {}
    focus() {}
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this);
    }
    text() { return this.textContent + this.children.map(child => child.text()).join(''); }
  }
  const state = {
    sessionId: 'demo-session', history: oldHistory,
    knowledgeVersion: savedVersion, lastActivityAt: Date.now(),
  };
  const storage = new Map([[key, JSON.stringify(state)]]);
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const env = {
    version: 'v1', failCheck: false, requests: [], windowHandlers: {}, get,
    stored: () => JSON.parse(storage.get(key)),
    submit: async () => {
      get('vl-ai-input').value = 'When is the Aurora Demo Evening?';
      await get('vl-ai-form').handlers.submit({preventDefault() {}});
    },
    open: async () => { get('vl-ai-toggle').handlers.click(); await flush(); },
  };
  const localStorage = {
    getItem: name => storage.get(name) ?? null,
    setItem: (name, value) => storage.set(name, value),
    removeItem: name => storage.delete(name),
  };
  env.externalUpdate = version => {
    storage.set(key, JSON.stringify({...env.stored(), history: [], knowledgeVersion: version}));
    env.windowHandlers.storage({key});
  };
  const window = {
    location: {hostname: '127.0.0.1'}, crypto: {randomUUID: () => 'test-id'},
    addEventListener: (name, handler) => { env.windowHandlers[name] = handler; },
    requestAnimationFrame: handler => handler(),
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
  };
  vm.runInNewContext(script, {
    window, localStorage, document: {getElementById: get, createElement: () => new Element()},
    setTimeout: window.setTimeout, clearTimeout: window.clearTimeout,
    AbortController, AbortSignal, URL, console: {error() {}},
    fetch: async (url, options) => {
      if (url.endsWith('/knowledge/version')) {
        if (env.failCheck) throw new Error('offline');
        return {ok: true, json: async () => ({knowledge_version: env.version})};
      }
      const payload = JSON.parse(options.body);
      env.requests.push(payload);
      const data = env.reply ? await env.reply() : {
        answer: 'I do not have enough information.', sources: [],
        knowledge_version: env.version, history_reset: false,
      };
      return {ok: true, json: async () => data};
    },
  });
  await flush();
  return env;
}

test('loading a page clears history saved before knowledge versions existed', async () => {
  const env = await widget(null);
  assert.deepEqual(env.stored().history, []);
  assert.equal(env.stored().knowledgeVersion, 'v1');
});

test('unchanged knowledge preserves follow-up history', async () => {
  const env = await widget();
  await env.open();
  await env.submit();
  assert.deepEqual(env.requests[0].history, oldHistory);
  assert.equal(env.requests[0].knowledge_version, 'v1');
});

test('opening the widget after an update clears saved history', async () => {
  const env = await widget();
  env.version = 'v2';
  await env.open();
  assert.deepEqual(env.stored().history, []);
  assert.equal(env.stored().knowledgeVersion, 'v2');
});

test('the next question after an update sends no expired history', async () => {
  const env = await widget();
  env.version = 'v2';
  await env.submit();
  assert.deepEqual(env.requests[0].history, []);
  assert.equal(env.requests[0].knowledge_version, 'v2');
  assert.equal(env.stored().history.length, 2);
  assert.ok(!JSON.stringify(env.stored()).includes('MAPLE-4827'));
});

test('a backend reset between version check and answer removes previous exchanges', async () => {
  const env = await widget();
  env.reply = async () => ({
    answer: 'Current knowledge only', sources: [], knowledge_version: 'v2', history_reset: true,
  });
  await env.submit();
  assert.equal(env.stored().knowledgeVersion, 'v2');
  assert.equal(env.stored().history.length, 2);
  assert.ok(!env.get('vl-ai-messages').text().includes('MAPLE-4827'));
});

test('a failed version check blocks the question and keeps the unsent draft', async () => {
  const env = await widget();
  env.failCheck = true;
  await env.submit();
  assert.equal(env.requests.length, 0);
  assert.equal(env.get('vl-ai-input').value, 'When is the Aurora Demo Evening?');
  assert.equal(env.get('vl-ai-send').disabled, false);
});

test('a knowledge update in another tab discards an in-flight old answer', async () => {
  const env = await widget();
  let finish;
  env.reply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  await flush();
  env.externalUpdate('v2');
  finish({answer: 'MAPLE-4827', sources: [], knowledge_version: 'v1'});
  await pending;
  assert.deepEqual(env.stored().history, []);
  assert.ok(!env.get('vl-ai-messages').text().includes('MAPLE-4827'));
});
