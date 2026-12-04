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
      this.hidden = false;
      this.checked = false;
      this.validityMessage = '';
      this.classList = {add() {}, remove() {}};
    }
    set innerHTML(value) { this.children = []; this.textContent = value; }
    appendChild(child) { child.parent = this; this.children.push(child); return child; }
    addEventListener(name, handler) { this.handlers[name] = handler; }
    setAttribute() {}
    focus() {}
    reset() {
      for (const id of ['vl-ai-contact-name', 'vl-ai-contact-email', 'vl-ai-contact-phone']) get(id).value = '';
      get('vl-ai-contact-consent').checked = false;
    }
    setCustomValidity(message) { this.validityMessage = message; }
    reportValidity() {
      return get('vl-ai-contact-name').value.trim() && get('vl-ai-contact-consent').checked &&
        !get('vl-ai-contact-email').validityMessage && !get('vl-ai-contact-phone').validityMessage;
    }
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this);
    }
    text() { return this.textContent + this.children.map(child => child.text()).join(''); }
    findByClass(name) {
      return [...(this.className === name ? [this] : []), ...this.children.flatMap(child => child.findByClass(name))];
    }
  }
  const state = {
    sessionId: 'demo-session', history: oldHistory,
    knowledgeVersion: savedVersion, lastActivityAt: Date.now(),
  };
  const storage = new Map([[key, JSON.stringify(state)]]);
  const elements = new Map();
  const timers = new Map();
  let nextTimerId = 0;
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const env = {
    version: 'v1', failCheck: false, requests: [], windowHandlers: {}, get,
    contacts: [],
    contactButtons: () => get('vl-ai-messages').findByClass('vl-ai-contact-open'),
    fireExpiryTimer: () => {
      const entry = [...timers].find(([, timer]) => timer.delay > 290000 && timer.delay <= 300050);
      assert.ok(entry, 'expected a five-minute expiry timer');
      timers.delete(entry[0]);
      entry[1].handler();
    },
    stored: () => JSON.parse(storage.get(key)),
    expire: () => storage.set(key, JSON.stringify({...env.stored(), lastActivityAt: Date.now() - 301000})),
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
    setTimeout: (handler, delay) => { const id = ++nextTimerId; timers.set(id, {handler, delay}); return id; },
    clearTimeout: id => timers.delete(id), setInterval: () => 1, clearInterval() {},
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
      if (url.endsWith('/follow-ups')) {
        env.contacts.push(payload);
        if (env.contactReply) return env.contactReply();
        return {ok: true, json: async () => ({saved: true})};
      }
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

async function interestedWidget() {
  const env = await widget();
  env.reply = async () => ({
    answer: 'Our team can follow up using the optional contact form.', sources: [],
    request_contact: true, knowledge_version: env.version,
  });
  await env.submit();
  return env;
}

function fillContact(env) {
  env.get('vl-ai-contact-name').value = 'Visitor';
  env.get('vl-ai-contact-email').value = 'visitor@example.com';
  env.get('vl-ai-contact-consent').checked = true;
}

const submitContact = env => env.get('vl-ai-contact-form').handlers.submit({preventDefault() {}});

test('the contact section appears only when the backend detects interest', async () => {
  const env = await widget();
  assert.equal(env.get('vl-ai-contact').hidden, true);
  await env.submit();
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.equal(env.contactButtons().length, 0);
  const interested = await interestedWidget();
  assert.equal(interested.get('vl-ai-contact').hidden, false);
  assert.equal(interested.contactButtons().length, 1);
});

test('contact submission sends consent and current conversation, without storing contact fields in browser storage', async () => {
  const env = await interestedWidget();
  fillContact(env);
  await submitContact(env);
  assert.equal(env.contacts.length, 1);
  assert.equal(env.contacts[0].email, 'visitor@example.com');
  assert.equal(env.contacts[0].consent, true);
  assert.deepEqual(env.contacts[0].history, env.stored().history);
  assert.equal(env.stored().contactSubmitted, true);
  assert.ok(!JSON.stringify(env.stored()).includes('visitor@example.com'));
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.get('vl-ai-contact-form').hidden, true);
  await env.submit();
  assert.equal(env.requests.at(-1).contact_status, 'submitted');
  assert.equal(env.get('vl-ai-contact-form').hidden, true);
});

test('contact submission requires a contact method and explicit consent', async () => {
  const env = await interestedWidget();
  env.get('vl-ai-contact-name').value = 'Visitor';
  env.get('vl-ai-contact-consent').checked = true;
  await submitContact(env);
  assert.equal(env.contacts.length, 0);
  env.get('vl-ai-contact-email').value = 'visitor@example.com';
  env.get('vl-ai-contact-consent').checked = false;
  await submitContact(env);
  assert.equal(env.contacts.length, 0);
});

test('a failed contact submission preserves the draft and permits retry', async () => {
  const env = await interestedWidget();
  fillContact(env);
  env.contactReply = async () => ({ok: false, json: async () => ({detail: 'Unavailable'})});
  await submitContact(env);
  assert.equal(env.get('vl-ai-contact-email').value, 'visitor@example.com');
  assert.equal(env.get('vl-ai-contact-form').hidden, false);
  assert.equal(env.get('vl-ai-contact-submit').disabled, false);
  assert.match(env.get('vl-ai-contact-status').textContent, /could not be saved/);
  env.contactReply = null;
  await submitContact(env);
  assert.equal(env.stored().contactSubmitted, true);
});

test('duplicate clicks while saving issue only one contact request', async () => {
  const env = await interestedWidget();
  fillContact(env);
  let finish;
  env.contactReply = () => new Promise(resolve => { finish = resolve; });
  const pending = submitContact(env);
  await submitContact(env);
  assert.equal(env.contacts.length, 1);
  finish({ok: true, json: async () => ({saved: true})});
  await pending;
});

test('dismissing the form persists for the session and informs the assistant', async () => {
  const env = await interestedWidget();
  fillContact(env);
  env.get('vl-ai-contact-dismiss').handlers.click();
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.equal(env.get('vl-ai-contact-email').value, '');
  await env.submit();
  assert.equal(env.requests.at(-1).contact_status, 'dismissed');
  assert.equal(env.get('vl-ai-contact').hidden, true);
});

test('session expiry clears contact fields and discards a late submission response', async () => {
  const env = await interestedWidget();
  fillContact(env);
  let finish;
  env.contactReply = () => new Promise(resolve => { finish = resolve; });
  const pending = submitContact(env);
  env.expire();
  await env.open();
  finish({ok: true, json: async () => ({saved: true})});
  await pending;
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.ok(!env.stored().contactSubmitted);
});

test('a cross-tab knowledge reset clears contact drafts', async () => {
  const env = await interestedWidget();
  fillContact(env);
  env.externalUpdate('v2');
  assert.equal(env.get('vl-ai-contact-email').value, '');
});

test('the reply button reopens a dismissed form without sending another chat request', async () => {
  const env = await interestedWidget();
  const button = env.contactButtons()[0];
  env.get('vl-ai-contact-dismiss').handlers.click();
  assert.equal(env.contactButtons()[0], button);
  assert.equal(env.get('vl-ai-contact').hidden, true);
  button.handlers.click();
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.stored().contactDismissed, false);
  assert.equal(env.requests.length, 1);
  fillContact(env);
  await submitContact(env);
  assert.equal(env.contacts.length, 1);
  assert.equal(env.contacts[0].history.length, 4);
});

test('after five-minute auto-close the reply button starts a fresh usable form without expired history', async () => {
  const env = await interestedWidget();
  fillContact(env);
  const previousSessionId = env.stored().sessionId;
  const button = env.contactButtons()[0];
  env.expire();
  env.fireExpiryTimer();
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.contactButtons()[0], button);
  button.handlers.click();
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.notEqual(env.stored().sessionId, previousSessionId);
  assert.deepEqual(env.stored().history, []);
  assert.ok(!env.get('vl-ai-messages').text().includes('MAPLE-4827'));
  assert.equal(env.contactButtons().length, 1);
  fillContact(env);
  await submitContact(env);
  assert.deepEqual(env.contacts[0].history, []);
  assert.equal(env.stored().contactSubmitted, true);
});

test('reopening a submitted request shows its confirmation and cannot create a duplicate', async () => {
  const env = await interestedWidget();
  fillContact(env);
  await submitContact(env);
  env.get('vl-ai-contact-dismiss').handlers.click();
  env.contactButtons()[0].handlers.click();
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.get('vl-ai-contact-form').hidden, true);
  assert.match(env.get('vl-ai-contact-status').textContent, /Thank you/);
  await submitContact(env);
  assert.equal(env.contacts.length, 1);
});
