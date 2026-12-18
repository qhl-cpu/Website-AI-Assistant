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
async function widget(savedVersion = 'v1', options = {}) {
  let now = options.now ?? Date.now();
  class Clock extends Date { static now() { return now; } }
  class Element {
    constructor(tagName) {
      this.tagName = tagName;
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
    append(...items) {
      for (const item of items) {
        if (typeof item === 'string') {
          const node = new Element();
          node.textContent = item;
          this.appendChild(node);
        } else this.appendChild(item);
      }
    }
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
    findByTagName(name) {
      return [...(this.tagName === name ? [this] : []), ...this.children.flatMap(child => child.findByTagName(name))];
    }
  }
  const state = options.state || {
    sessionId: 'demo-session', history: oldHistory,
    knowledgeVersion: savedVersion, lastActivityAt: now,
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
    version: options.version ?? 'v1', failCheck: false, requests: [], windowHandlers: {}, get,
    contacts: [],
    contactButtons: () => get('vl-ai-messages').findByClass('vl-ai-contact-open'),
    fireExpiryTimer: () => {
      const entry = [...timers].find(([, timer]) => timer.delay > 100000);
      assert.ok(entry, 'expected a session lifecycle timer');
      timers.delete(entry[0]);
      entry[1].handler();
    },
    stored: () => JSON.parse(storage.get(key)),
    expire: () => storage.set(key, JSON.stringify({...env.stored(), lastActivityAt: now - 86400001})),
    advance: ms => { now += ms; },
    reload: () => widget(env.version, {state: env.stored(), now, version: env.version}),
    resume: () => get('vl-ai-continue').handlers.click(),
    newChat: () => get('vl-ai-start-new').handlers.click(),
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
  env.replaceState = state => {
    storage.set(key, JSON.stringify(state));
    env.windowHandlers.storage({key});
  };
  env.externalUpdate = version => {
    storage.set(key, JSON.stringify({...env.stored(), history: [], knowledgeVersion: version}));
    env.windowHandlers.storage({key});
  };
  let uuid = 0;
  const document = {getElementById: get, createElement: tagName => new Element(tagName),
    addEventListener: (name, handler) => { env.windowHandlers[name] = handler; }};
  const window = {
    location: {hostname: '127.0.0.1'},
    innerWidth: options.width ?? 1024,
    crypto: {randomUUID: () => '00000000-0000-4000-8000-' + String(++uuid).padStart(12, '0')},
    addEventListener: (name, handler) => { env.windowHandlers[name] = handler; },
    requestAnimationFrame: handler => handler(),
    setTimeout: (handler, delay) => { const id = ++nextTimerId; timers.set(id, {handler, delay}); return id; },
    clearTimeout: id => timers.delete(id), setInterval: () => 1, clearInterval() {},
  };
  vm.runInNewContext(script, {
    window, localStorage, document, Date: Clock,
    setTimeout: window.setTimeout, clearTimeout: window.clearTimeout,
    AbortController, AbortSignal, URL, console: {error() {}},
    fetch: async (url, options) => {
      if (url.endsWith('/knowledge/version')) {
        if (env.versionReply) return env.versionReply();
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
      if (env.chatResponse) return env.chatResponse();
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
  assert.ok(!JSON.stringify(env.stored().history).includes('MAPLE-4827'));
  assert.ok(env.get('vl-ai-messages').text().includes('MAPLE-4827'));
});

test('a backend reset preserves visible exchanges but clears AI context', async () => {
  const env = await widget();
  env.reply = async () => ({
    answer: 'Current knowledge only', sources: [], knowledge_version: 'v2', history_reset: true,
  });
  await env.submit();
  assert.equal(env.stored().knowledgeVersion, 'v2');
  assert.equal(env.stored().history.length, 2);
  assert.ok(env.get('vl-ai-messages').text().includes('MAPLE-4827'));
});

test('a failed version check blocks the question and keeps the unsent draft', async () => {
  const env = await widget();
  env.failCheck = true;
  await env.submit();
  assert.equal(env.requests.length, 0);
  assert.equal(env.get('vl-ai-input').value, 'When is the Aurora Demo Evening?');
  assert.equal(env.get('vl-ai-send').disabled, false);
});

test('visitors can draft but cannot send during the version check or answer', async () => {
  const env = await widget();
  const input = env.get('vl-ai-input');
  const send = env.get('vl-ai-send');
  const submit = () => env.get('vl-ai-form').handlers.submit({preventDefault() {}});
  let checked, answered;
  env.versionReply = () => new Promise(resolve => { checked = resolve; });
  env.reply = () => new Promise(resolve => { answered = resolve; });
  const pending = env.submit();
  assert.equal(input.value, '');
  assert.equal(input.disabled, false);
  input.value = 'How do I';
  input.handlers.input();
  assert.equal(send.disabled, true);
  await submit();
  assert.equal(env.requests.length, 0);
  checked({ok: true, json: async () => ({knowledge_version: 'v1'})});
  await flush();
  assert.equal(env.requests[0].message, 'When is the Aurora Demo Evening?');
  assert.equal(input.value, 'How do I');
  assert.equal(input.disabled, false);
  input.value += ' book?';
  input.handlers.input();
  assert.equal(send.disabled, true);
  await submit();
  answered({answer: 'Tomorrow', knowledge_version: 'v1'});
  await pending;
  assert.equal(env.requests.length, 1);
  assert.equal(input.value, 'How do I book?');
  assert.equal(send.disabled, false);
  env.versionReply = env.reply = null;
  await submit();
  assert.equal(env.requests[1].message, 'How do I book?');
  assert.equal(env.requests[1].history.at(-1).content, 'Tomorrow');
});

test('failed checks, timeouts and rate limits do not overwrite a new draft', async () => {
  for (const failure of ['check', 'timeout', 'rate limit']) {
    const env = await widget();
    env.failCheck = failure === 'check';
    env.chatResponse = () => {
      if (failure === 'timeout') throw Object.assign(new Error(), {name: 'AbortError'});
      return {ok: false, status: 429, headers: {get: () => '10'}, json: async () => ({detail: 'Wait'})};
    };
    const pending = env.submit();
    const input = env.get('vl-ai-input');
    input.value = 'My next question';
    input.handlers.input();
    await pending;
    assert.equal(input.value, 'My next question');
    assert.equal(input.disabled, false);
    assert.equal(env.get('vl-ai-send').disabled, failure === 'rate limit');
    assert.match(env.get('vl-ai-messages').text(), /When is the Aurora Demo Evening/);
  }
});

test('a knowledge update in another tab discards an in-flight old answer', async () => {
  const env = await widget();
  let finish;
  env.reply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  await flush();
  env.externalUpdate('v2');
  finish({answer: 'LATE STALE ANSWER', sources: [], knowledge_version: 'v1'});
  await pending;
  assert.deepEqual(env.stored().history, []);
  assert.ok(env.get('vl-ai-messages').text().includes('MAPLE-4827'));
  assert.ok(!env.get('vl-ai-messages').text().includes('LATE STALE ANSWER'));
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

test('analytics uses a separate identifier that survives reload and resets with a new chat', async () => {
  const env = await widget();
  await env.submit();
  const first = env.requests[0];
  assert.ok(first.analytics_id);
  assert.notEqual(first.analytics_id, first.session_id);
  const restored = await env.reload();
  await restored.submit();
  assert.equal(restored.requests.at(-1).analytics_id, first.analytics_id);
  restored.newChat();
  await restored.submit();
  assert.notEqual(restored.requests.at(-1).analytics_id, first.analytics_id);
});

test('booking appears before sources and both actions remain accessible on desktop and mobile', async () => {
  const bookingReply = {
    answer: 'Book a complimentary consultation or ask us to call.\n\nWould you like to know how to prepare?',
    show_booking: true, request_contact: true, knowledge_version: 'v1',
    sources: [{title: 'Consultation guide', url: 'https://www.vancouverlaser.com/'}],
  };
  const env = await widget();
  env.reply = async () => bookingReply;
  await env.submit();
  const log = env.get('vl-ai-messages');
  const booking = log.findByClass('vl-ai-booking-open')[0];
  const sources = log.findByClass('vl-ai-sources')[0];
  assert.ok(booking && sources);
  assert.equal(booking.parent.children.indexOf(booking) + 1, booking.parent.children.indexOf(sources));
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.contactButtons().length, 1);

  const restored = await env.reload();
  assert.equal(restored.get('vl-ai-messages').findByClass('vl-ai-booking-open').length, 1);
  await restored.submit();
  assert.equal(restored.requests.at(-1).follow_up_offered, true);
  assert.equal(restored.get('vl-ai-messages').findByClass('vl-ai-booking-open').length, 1);

  const mobile = await widget('v1', {width: 375});
  mobile.reply = async () => bookingReply;
  await mobile.submit();
  assert.equal(mobile.get('vl-ai-contact').hidden, false);
  assert.notEqual(mobile.get('vl-ai-panel').inert, true);
  assert.equal(mobile.get('vl-ai-messages').findByClass('vl-ai-booking-open').length, 1);
  assert.ok(mobile.get('vl-ai-messages').text().includes('Would you like to know how to prepare?'));
  assert.equal(mobile.contactButtons().length, 1);
  mobile.contactButtons()[0].handlers.click();
  assert.equal(mobile.get('vl-ai-contact').hidden, false);
});

test('the booking iframe loads on click and accepts messages only from the active booking frame', async () => {
  const env = await widget();
  env.reply = async () => ({answer: 'You can book a consultation.', show_booking: true, knowledge_version: env.version});
  await env.submit();
  const booking = env.get('vl-ai-messages').findByClass('vl-ai-booking-open')[0];
  const frame = env.get('vl-booking-iframe');
  const dialog = env.get('vl-ai-booking-dialog');
  const scroll = env.get('vl-ai-booking-scroll');
  const origin = 'https://booking.vancouverlaser.com';
  frame.hasAttribute = name => name === 'src' && Boolean(frame.src);
  frame.style = {};
  frame.contentWindow = {};
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  dialog.getBoundingClientRect = () => ({left: 20, right: 300, top: 20, bottom: 400});
  scroll.scrollTo = options => { scroll.lastTop = options.top; };
  const message = (data, override = {}) => env.windowHandlers.message({
    origin, source: frame.contentWindow, data: {source: 'vl-booking', ...data}, ...override,
  });

  assert.equal(frame.src, undefined);
  booking.handlers.click();
  assert.equal(dialog.open, true);
  assert.equal(frame.src, origin + '/');
  message({type: 'resize', height: 1400}, {origin: 'https://other.example'});
  message({type: 'resize', height: 1400}, {source: {}});
  message({type: 'resize', height: 1400, source: 'other'});
  message({type: 'resize', height: 10000});
  assert.equal(frame.style.height, undefined);
  message({type: 'resize', height: 1400.2});
  assert.equal(frame.style.height, '1401px');
  message({type: 'scroll-to-top'});
  assert.equal(scroll.lastTop, 0);
  const inside = {target: dialog, clientX: 50, clientY: 50};
  const outside = {target: dialog, clientX: 10, clientY: 10};
  dialog.handlers.pointerdown(inside);
  dialog.handlers.click(inside);
  assert.equal(dialog.open, true);
  dialog.handlers.pointerdown(inside);
  dialog.handlers.click(outside);
  assert.equal(dialog.open, true);
  dialog.handlers.pointerdown(outside);
  dialog.handlers.click(outside);
  assert.equal(dialog.open, false);
  message({type: 'resize', height: 1700});
  assert.equal(frame.style.height, '1401px');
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

test('starting a new chat clears contact fields and discards a late submission response', async () => {
  const env = await interestedWidget();
  fillContact(env);
  let finish;
  env.contactReply = () => new Promise(resolve => { finish = resolve; });
  const pending = submitContact(env);
  env.newChat();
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

test('a follow-up button resumes a paused consultation without restoring cleared drafts', async () => {
  const env = await interestedWidget();
  const previousSessionId = env.stored().sessionId;
  const button = env.contactButtons()[0];
  env.get('vl-ai-contact-dismiss').handlers.click();
  env.advance(30 * 60 * 1000);
  env.fireExpiryTimer();
  assert.equal(env.get('vl-ai-session-choice').hidden, false);
  assert.equal(env.contactButtons()[0], button);
  button.handlers.click();
  assert.equal(env.get('vl-ai-session-choice').hidden, true);
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.stored().sessionId, previousSessionId);
  fillContact(env);
  await submitContact(env);
  assert.equal(env.contacts[0].history.length, 4);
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


test('refresh restores visible history, links, and the manual follow-up button', async () => {
  const env = await widget();
  env.reply = async () => ({answer: 'Sofwave information', request_contact: true,
    sources: [{title: 'Sofwave', url: 'https://www.vancouverlaser.com/sofwave/'}],
    inline_links: [{start: 0, end: 7, url: 'https://www.vancouverlaser.com/sofwave/'}],
    knowledge_version: 'v1'});
  await env.submit();
  env.get('vl-ai-contact-dismiss').handlers.click();
  const restored = await env.reload();
  assert.equal(restored.stored().sessionId, env.stored().sessionId);
  assert.deepEqual(restored.stored().history, env.stored().history);
  assert.match(restored.get('vl-ai-messages').text(), /MAPLE-4827/);
  assert.match(restored.get('vl-ai-messages').text(), /Sofwave/);
  assert.equal(restored.contactButtons().length, 1);
  assert.match(restored.contactButtons()[0].text(), /follow-up from our team/);
  assert.equal(restored.get('vl-ai-contact').hidden, true);
  restored.contactButtons()[0].handlers.click();
  assert.equal(restored.get('vl-ai-contact').hidden, false);
  assert.equal(restored.requests.length, 0);
  assert.equal(restored.stored().transcript.at(-1).inline_links.length, 1);
});

test('clinic phone numbers use the gold inline-link style and the device dialer', async () => {
  const env = await widget();
  const numbers = ['+1 (604) 708-9891', '604.708.9891', '(604) 708-9891', '604-708-9891', '6047089891'];
  const answer = '📞 Call ' + numbers.join(' or ') + '.';
  env.reply = async () => ({answer, knowledge_version: 'v1'});
  await env.submit();
  const bubble = env.get('vl-ai-messages').children.at(-1).children[0];
  assert.equal(bubble.text(), answer);
  const links = bubble.findByClass('vl-ai-inline-link');
  assert.deepEqual(links.map(link => link.textContent), numbers);
  for (const link of links) {
    assert.equal(link.href, 'tel:+16047089891');
    assert.equal(link.target, undefined);
  }
});

test('website links and clinic phone links coexist and survive a reload', async () => {
  const env = await widget();
  const answer = '📞 +1 (604) 708-9891. See Sofwave or call 604.708.9891.';
  const start = Array.from(answer.slice(0, answer.indexOf('Sofwave'))).length;
  const url = 'https://www.vancouverlaser.com/sofwave/';
  env.reply = async () => ({answer, knowledge_version: 'v1',
    inline_links: [{start, end: start + 7, url}]});
  await env.submit();
  for (const current of [env, await env.reload()]) {
    const bubble = current.get('vl-ai-messages').children.at(-1).children[0];
    const links = bubble.findByClass('vl-ai-inline-link');
    assert.equal(bubble.text(), answer);
    assert.deepEqual(links.map(link => link.href), ['tel:+16047089891', url, 'tel:+16047089891']);
    assert.equal(links[1].target, '_blank');
  }
});

test('other numbers, longer identifiers, raw URLs, and markup remain plain text', async () => {
  const env = await widget();
  const answer = '604.879.9896 160470898910 x6047089891 https://example.com/6047089891 www.example.com/6047089891 <img src=x onerror=alert(1)>';
  env.reply = async () => ({answer, knowledge_version: 'v1',
    inline_links: [{start: 0, end: 12, url: 'javascript:alert(1)'}]});
  await env.submit();
  const bubble = env.get('vl-ai-messages').children.at(-1).children[0];
  assert.equal(bubble.text(), answer);
  assert.equal(bubble.findByClass('vl-ai-inline-link').length, 0);
});

test('contact details and clinic hours render bold labels and keep the phone clickable', async () => {
  const env = await widget();
  const answer = 'Contact us:\n- **Phone**: +1 (604) 708-9891\n- **Email**: info@vancouverlaser.com\n- **Address**: 750 W Broadway\n\nOur clinic hours are:\n- **Monday to Friday**: 9am to 6pm\n- **Saturday**: 9am to 4pm';
  env.reply = async () => ({answer, knowledge_version: 'v1'});
  await env.submit();
  for (const current of [env, await env.reload()]) {
    const bubble = current.get('vl-ai-messages').children.at(-1).children[0];
    assert.equal(bubble.text(), answer.replaceAll('**', ''));
    assert.deepEqual(bubble.findByTagName('strong').map(node => node.text()),
      ['Phone', 'Email', 'Address', 'Monday to Friday', 'Saturday']);
    assert.equal(bubble.findByClass('vl-ai-inline-link')[0].href, 'tel:+16047089891');
    assert.equal(current.stored().transcript.at(-1).content, answer);
  }
});

test('bold page names keep Unicode link positions and bold phone numbers still dial', async () => {
  const env = await widget();
  const answer = '📞 **Sofwave and Botox**: call **+1 (604) 708-9891**. Read **Acne** information.';
  const inline_links = ['Sofwave', 'Botox', 'Acne'].map(name => {
    const start = Array.from(answer.slice(0, answer.indexOf(name))).length;
    return {start, end: start + name.length, url: 'https://www.vancouverlaser.com/' + name.toLowerCase() + '/'};
  });
  env.reply = async () => ({answer, inline_links, knowledge_version: 'v1'});
  await env.submit();
  const bubble = env.get('vl-ai-messages').children.at(-1).children[0];
  assert.equal(bubble.text(), answer.replaceAll('**', ''));
  const strong = bubble.findByTagName('strong');
  assert.deepEqual(strong.map(node => node.text()), ['Sofwave and Botox', '+1 (604) 708-9891', 'Acne']);
  assert.deepEqual(strong[0].findByTagName('a').map(link => link.href), inline_links.slice(0, 2).map(link => link.url));
  assert.equal(strong[1].findByTagName('a')[0].href, 'tel:+16047089891');
  assert.equal(strong[2].findByTagName('a')[0].href, inline_links[2].url);
});

test('bold formatting never interprets HTML, and incomplete markers remain visible', async () => {
  const env = await widget();
  const answer = '**<img src=x onerror=alert(1)>**\n** **\nAn unfinished **Saturday';
  env.reply = async () => ({answer, knowledge_version: 'v1'});
  await env.submit();
  const bubble = env.get('vl-ai-messages').children.at(-1).children[0];
  assert.equal(bubble.text(), '<img src=x onerror=alert(1)>\n** **\nAn unfinished **Saturday');
  assert.deepEqual(bubble.findByTagName('strong').map(node => node.text()), ['<img src=x onerror=alert(1)>']);
  assert.equal(bubble.findByTagName('img').length, 0);
});

test('29 minutes of inactivity keeps the consultation active', async () => {
  const env = await widget();
  env.advance(29 * 60 * 1000);
  await env.open();
  assert.equal(env.get('vl-ai-session-choice').hidden, true);
  await env.submit();
  assert.deepEqual(env.requests[0].history, oldHistory);
});

test('30 minutes pauses without clearing chat or contact drafts; Continue preserves the session', async () => {
  const env = await interestedWidget();
  fillContact(env);
  env.get('vl-ai-input').value = 'My unfinished question';
  const before = env.stored();
  env.advance(30 * 60 * 1000);
  env.fireExpiryTimer();
  assert.equal(env.get('vl-ai-session-choice').hidden, false);
  assert.equal(env.get('vl-ai-input').disabled, true);
  assert.equal(env.get('vl-ai-contact-email').value, 'visitor@example.com');
  assert.equal(env.get('vl-ai-input').value, 'My unfinished question');
  assert.deepEqual(env.stored(), before);
  env.resume();
  assert.equal(env.get('vl-ai-session-choice').hidden, true);
  assert.equal(env.get('vl-ai-input').disabled, false);
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.stored().sessionId, before.sessionId);
  assert.deepEqual(env.stored().history, before.history);
});

test('opening or reloading a paused chat does not silently resume it', async () => {
  const env = await widget();
  const lastActivity = env.stored().lastActivityAt;
  env.advance(31 * 60 * 1000);
  await env.open();
  assert.equal(env.get('vl-ai-session-choice').hidden, false);
  assert.equal(env.stored().lastActivityAt, lastActivity);
  const restored = await env.reload();
  assert.equal(restored.get('vl-ai-session-choice').hidden, false);
  assert.equal(restored.stored().lastActivityAt, lastActivity);
  await restored.submit();
  assert.equal(restored.requests.length, 0);
  restored.resume();
  await restored.submit();
  assert.deepEqual(restored.requests[0].history, oldHistory);
});

test('chat typing and contact typing extend activity without a model call', async () => {
  const env = await interestedWidget();
  const id = env.stored().sessionId;
  for (let i = 0; i < 4; i++) {
    env.advance(20 * 60 * 1000);
    env.get('vl-ai-input').value = 'Still typing';
    env.get('vl-ai-input').handlers.input();
    env.advance(20 * 60 * 1000);
    env.get('vl-ai-contact-form').handlers.input();
  }
  assert.equal(env.stored().sessionId, id);
  assert.equal(env.get('vl-ai-session-choice').hidden, true);
  assert.equal(env.requests.length, 1);
});

test('24 hours clears local transcript, AI history, contact draft, and follow-up buttons', async () => {
  const env = await interestedWidget();
  fillContact(env);
  const id = env.stored().sessionId;
  env.advance(24 * 60 * 60 * 1000);
  env.fireExpiryTimer();
  assert.notEqual(env.stored().sessionId, id);
  assert.deepEqual(env.stored().history, []);
  assert.deepEqual(env.stored().transcript, []);
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.contactButtons().length, 0);
  assert.ok(!env.get('vl-ai-messages').text().includes('MAPLE-4827'));
  assert.match(env.get('vl-ai-session-notice').text(), /24 hours/);
  assert.match(env.get('vl-ai-session-notice').text(), /If you requested a follow-up, the clinic still has your request\./);
  const restored = await env.reload();
  assert.match(restored.get('vl-ai-session-notice').text(), /24 hours/);
});

test('expired history is cleared on reload even if browser timers never ran', async () => {
  const env = await widget();
  env.advance(24 * 60 * 60 * 1000);
  const restored = await env.reload();
  assert.deepEqual(restored.stored().history, []);
  assert.deepEqual(restored.stored().transcript, []);
  assert.match(restored.get('vl-ai-session-notice').text(), /24 hours/);
});

test('sending a new message immediately dismisses the expiry notice and keeps it hidden after reload', async () => {
  const env = await widget();
  env.advance(24 * 60 * 60 * 1000);
  env.fireExpiryTimer();
  assert.equal(env.get('vl-ai-session-notice').hidden, false);
  let finish;
  env.versionReply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  assert.equal(env.get('vl-ai-session-notice').hidden, true);
  assert.equal(env.get('vl-ai-session-notice').textContent, '');
  assert.equal(env.stored().notice, null);
  finish({ok: true, json: async () => ({knowledge_version: 'v1'})});
  await pending;
  assert.equal(env.get('vl-ai-session-notice').hidden, true);
  const restored = await env.reload();
  assert.equal(restored.get('vl-ai-session-notice').hidden, true);
});

test('sending dismisses knowledge notices, including updates found before sending the question', async () => {
  for (const updateOnOpen of [true, false]) {
    const env = await widget();
    env.version = 'v2';
    if (updateOnOpen) {
      await env.open();
      assert.equal(env.get('vl-ai-session-notice').hidden, false);
    }
    await env.submit();
    assert.equal(env.get('vl-ai-session-notice').hidden, true);
    assert.equal(env.stored().notice, null);
    assert.deepEqual(env.requests[0].history, []);
    assert.equal((await env.reload()).get('vl-ai-session-notice').hidden, true);
  }
});

test('typing or submitting an empty message does not dismiss a session notice', async () => {
  const env = await widget();
  env.advance(24 * 60 * 60 * 1000);
  env.fireExpiryTimer();
  env.get('vl-ai-input').value = 'draft';
  env.get('vl-ai-input').handlers.input();
  assert.equal(env.get('vl-ai-session-notice').hidden, false);
  env.get('vl-ai-input').value = '   ';
  await env.get('vl-ai-form').handlers.submit({preventDefault() {}});
  assert.equal(env.get('vl-ai-session-notice').hidden, false);
  assert.equal(env.stored().notice, 'expired');
  assert.equal(env.requests.length, 0);
});

test('starting a new consultation clears drafts and local history', async () => {
  const env = await interestedWidget();
  fillContact(env);
  env.get('vl-ai-input').value = 'draft';
  const id = env.stored().sessionId;
  env.newChat();
  assert.notEqual(env.stored().sessionId, id);
  assert.deepEqual(env.stored().history, []);
  assert.deepEqual(env.stored().transcript, []);
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.get('vl-ai-input').value, '');
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.equal(env.contactButtons().length, 0);
});

test('waiting for a chat answer does not pause or expire the session', async () => {
  const env = await widget();
  let finish;
  env.reply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  await flush();
  const id = env.stored().sessionId;
  env.advance(24 * 60 * 60 * 1000);
  env.fireExpiryTimer();
  assert.equal(env.stored().sessionId, id);
  assert.equal(env.get('vl-ai-session-choice').hidden, true);
  finish({answer: 'Here is your answer', knowledge_version: 'v1'});
  await pending;
  assert.equal(env.stored().history.length, 4);
});

test('waiting for a contact submission does not clear the form or expire the session', async () => {
  const env = await interestedWidget();
  fillContact(env);
  let finish;
  env.contactReply = () => new Promise(resolve => { finish = resolve; });
  const pending = submitContact(env);
  const id = env.stored().sessionId;
  env.advance(24 * 60 * 60 * 1000);
  env.fireExpiryTimer();
  assert.equal(env.stored().sessionId, id);
  assert.equal(env.get('vl-ai-contact-email').value, 'visitor@example.com');
  finish({ok: true, json: async () => ({saved: true})});
  await pending;
  assert.equal(env.stored().contactSubmitted, true);
});

test('starting a new chat while an answer is pending discards the old answer', async () => {
  const env = await widget();
  let finish;
  env.reply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  await flush();
  env.newChat();
  finish({answer: 'LATE ANSWER', knowledge_version: 'v1'});
  await pending;
  assert.deepEqual(env.stored().history, []);
  assert.deepEqual(env.stored().transcript, []);
  assert.ok(!env.get('vl-ai-messages').text().includes('LATE ANSWER'));
});

test('knowledge updates preserve the transcript and follow-up entry across refresh', async () => {
  const env = await interestedWidget();
  env.version = 'v2';
  await env.open();
  assert.deepEqual(env.stored().history, []);
  assert.equal(env.contactButtons().length, 1);
  assert.match(env.get('vl-ai-session-notice').text(), /latest information/);
  const restored = await env.reload();
  assert.deepEqual(restored.stored().history, []);
  assert.equal(restored.contactButtons().length, 1);
  assert.match(restored.get('vl-ai-messages').text(), /MAPLE-4827/);
  restored.contactButtons()[0].handlers.click();
  fillContact(restored);
  await submitContact(restored);
  assert.deepEqual(restored.contacts[0].history, []);
});

test('new-chat changes in another tab clear the old display and drafts', async () => {
  const env = await interestedWidget();
  fillContact(env);
  const other = {...env.stored(), sessionId: 'another-session', history: [], transcript: [],
    contactOffered: false, contactSubmitted: false, contactDismissed: false};
  // Represent another tab replacing the browser's shared conversation state.
  env.replaceState(other);
  assert.deepEqual(env.stored().history, []);
  assert.equal(env.get('vl-ai-contact-email').value, '');
  assert.equal(env.contactButtons().length, 0);
  assert.ok(!env.get('vl-ai-messages').text().includes('MAPLE-4827'));
});


test('legacy dismissed contact invitations regain a manual button during migration', async () => {
  const env = await widget('v1', {state: {sessionId: 'legacy', history: oldHistory,
    knowledgeVersion: 'v1', contactDismissed: true, lastActivityAt: Date.now()}});
  assert.equal(env.get('vl-ai-contact').hidden, true);
  assert.equal(env.contactButtons().length, 1);
  env.contactButtons()[0].handlers.click();
  assert.equal(env.get('vl-ai-contact').hidden, false);
  assert.equal(env.requests.length, 0);
});

test('new chat during the knowledge check prevents the old question from being sent', async () => {
  const env = await widget();
  let finish;
  env.versionReply = () => new Promise(resolve => { finish = resolve; });
  const pending = env.submit();
  await flush();
  env.newChat();
  finish({ok: true, json: async () => ({knowledge_version: 'v1'})});
  await pending;
  assert.equal(env.requests.length, 0);
  assert.deepEqual(env.stored().history, []);
  assert.deepEqual(env.stored().transcript, []);
  assert.equal(env.get('vl-ai-input').disabled, false);
});

test('history and transcript stay bounded without sending display metadata to the model', async () => {
  const env = await widget();
  env.reply = async () => ({answer: 'x'.repeat(4000), request_contact: true, knowledge_version: 'v1'});
  for (let i = 0; i < 35; i++) await env.submit();
  const state = env.stored();
  assert.ok(state.history.length <= 60);
  assert.ok(state.transcript.length <= 60);
  for (const list of [state.history, state.transcript]) {
    assert.ok(list.reduce((sum, message) => sum + message.content.length, 0) <= 60000);
  }
  assert.ok(env.requests.at(-1).history.every(message => Object.keys(message).length === 2));
  assert.ok(state.transcript.some(message => message.request_contact));
});


test('the next question reports whether the previous reply actually offered human follow-up', async () => {
  const env = await widget();
  await env.submit();
  assert.equal(env.requests.at(-1).follow_up_offered, false);
  env.reply = async () => ({answer: 'Our team can follow up.', request_contact: true, knowledge_version: 'v1'});
  await env.submit();
  env.reply = null;
  await env.submit();
  assert.equal(env.requests.at(-1).follow_up_offered, true);
  await env.submit();
  assert.equal(env.requests.at(-1).follow_up_offered, false);
  env.newChat();
  await env.submit();
  assert.equal(env.requests.at(-1).follow_up_offered, false);
});
