const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../backend/app/admin/knowledge.html'), 'utf8');
const script = html.match(/<script\b[^>]*>([\s\S]*?)<\/script>/)[1];
const flush = () => new Promise(resolve => setImmediate(resolve));

// Run the actual admin page with in-memory files and HTTP responses only.
async function library({internal = false, confirmUpload = true, replies = [], sources = []} = {}) {
  const elements = new Map();
  const progress = [];
  class Element {
    constructor(id) {
      this.id = id;
      this.value = '';
      this.files = [];
      this.children = [];
      this.handlers = {};
      this.dataset = {};
      this.classList = {toggle() {}};
    }
    set textContent(value) {
      this.text = value;
      if (this.id === 'feedback') progress.push(value);
    }
    get textContent() { return this.text || ''; }
    addEventListener(name, handler) { this.handlers[name] = handler; }
    setAttribute() {}
    append(...children) { this.children.push(...children); }
    replaceChildren() { this.children = []; }
    insertRow() { const row = new Element(); this.append(row); return row; }
    insertCell() { return this.insertRow(); }
    querySelector() { return this.description ||= new Element(); }
    reset() {
      if (this.id === 'add-file') get('new-file').files = [];
      if (this.id === 'replace-file') get('replacement').files = [];
    }
    close() { this.open = false; }
    showModal() { this.open = true; }
    descendants() { return this.children.flatMap(child => [child, ...child.descendants()]); }
  }
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element(id));
    return elements.get(id);
  };
  const requests = [];
  const confirmations = [];
  let activeUploads = 0;
  let maxActiveUploads = 0;
  let uploadIndex = 0;
  vm.runInNewContext(script, {
    document: {
      body: {dataset: internal ? {library: 'internal'} : {}},
      getElementById: get,
      createElement: () => new Element(),
      querySelectorAll: () => [...elements.values()],
    },
    confirm: message => { confirmations.push(message); return confirmUpload; },
    fetch: async (url, options) => {
      requests.push({url, ...options});
      if (url.endsWith('/sources')) return {ok: true, status: 200, json: async () => ({sources})};
      activeUploads++;
      maxActiveUploads = Math.max(maxActiveUploads, activeUploads);
      const reply = replies[uploadIndex++] || {};
      await flush();
      activeUploads--;
      if (reply.networkError) throw new Error('Network unavailable. Reload the list before retrying.');
      return {ok: !reply.status || reply.status < 400, status: reply.status || 200,
        json: async () => reply};
    },
  });
  get('token').value = 'synthetic-admin-token';
  get('login').handlers.submit({preventDefault() {}});
  await flush();
  return {
    get, requests, confirmations, progress,
    maxActiveUploads: () => maxActiveUploads,
    uploads: () => requests.filter(request => request.method === 'POST'),
    submit: files => {
      get('new-file').files = files;
      return get('add-file').handlers.submit({preventDefault() {}, currentTarget: get('add-file')});
    },
  };
}

const files = [{name: 'policy.pdf'}, {name: '员工培训.docx'}, {name: 'notes.md'}];

test('new uploads allow multiple files while replacement stays single-file', () => {
  assert.match(html.match(/<input id="new-file"[^>]*>/)[0], /\bmultiple\b/);
  assert.doesNotMatch(html.match(/<input id="replacement"[^>]*>/)[0], /\bmultiple\b/);
});

test('public files upload sequentially with one consent prompt and individual results', async () => {
  const env = await library();
  await env.submit(files);
  assert.equal(env.maxActiveUploads(), 1);
  assert.deepEqual(env.uploads().map(request => request.body), files);
  assert.equal(env.confirmations.length, 1);
  assert.match(env.confirmations[0], /all 3 selected files/);
  for (const request of env.uploads()) {
    assert.equal(request.url, '/admin/knowledge/files');
    assert.equal(request.headers['X-Knowledge-Public'], 'yes');
    assert.equal(request.headers['X-Knowledge-Filename'], encodeURIComponent(request.body.name));
  }
  assert.match(env.get('feedback').textContent, /Uploaded and indexed 3 of 3 files/);
  for (const file of files) assert.ok(env.get('feedback').textContent.includes(file.name));
  assert.ok(env.progress.some(message => message.includes('Uploading 2 / 3')));
  assert.equal(env.get('new-file').files.length, 0);
  assert.equal(env.requests.filter(request => request.url.endsWith('/sources')).length, 2);
});

test('internal uploads stay in the employee library and need no public consent', async () => {
  const env = await library({internal: true});
  await env.submit(files);
  assert.equal(env.uploads().length, 3);
  assert.equal(env.confirmations.length, 0);
  for (const request of env.uploads()) {
    assert.equal(request.url, '/admin/internal/knowledge/files');
    assert.equal(request.headers['X-Knowledge-Public'], undefined);
  }
});

test('one rejected file does not stop later uploads or hide successful results', async () => {
  const env = await library({replies: [{}, {status: 422, detail: 'Files must be 20 MB or smaller.'}, {}]});
  await env.submit(files);
  assert.equal(env.uploads().length, 3);
  const message = env.get('feedback').textContent;
  assert.match(message, /Uploaded and indexed 2 of 3 files/);
  assert.ok(message.includes('员工培训.docx · Files must be 20 MB or smaller.'));
  assert.ok(message.includes('notes.md · Uploaded and indexed.'));
  assert.equal(env.get('new-file').files.length, 0);
});

test('an expired login stops the queue and identifies files that were not uploaded', async () => {
  const env = await library({replies: [{}, {status: 401, detail: 'Enter the administrator access token.'}]});
  await env.submit(files);
  assert.equal(env.uploads().length, 2);
  assert.equal(env.get('workspace').hidden, true);
  assert.match(env.get('feedback').textContent, /Uploaded and indexed 1 of 3 files/);
  assert.ok(env.get('feedback').textContent.includes('notes.md · Not uploaded. Sign in again before retrying.'));
});

test('canceling public consent or submitting no files sends no uploads', async () => {
  const canceled = await library({confirmUpload: false});
  await canceled.submit(files);
  assert.equal(canceled.uploads().length, 0);
  assert.equal(canceled.get('new-file').files.length, 3);
  const empty = await library();
  await empty.submit([]);
  assert.equal(empty.uploads().length, 0);
  assert.equal(empty.confirmations.length, 0);
});

test('repeated submits during a batch cannot duplicate uploads', async () => {
  const env = await library();
  const pending = env.submit(files);
  await env.submit(files);
  await pending;
  assert.equal(env.uploads().length, 3);
  assert.equal(env.confirmations.length, 1);
});

test('file replacement keeps its existing source ID and single-file request', async () => {
  const env = await library({sources: [{id: 'existing-file', title: 'Policy', kind: 'file'}]});
  const replace = env.get('rows').descendants().find(element => element.textContent === 'Replace');
  replace.handlers.click();
  env.get('replacement').files = [files[0]];
  env.get('replace-file').handlers.submit({preventDefault() {}});
  await flush();
  await flush();
  assert.equal(env.uploads().length, 1);
  assert.equal(env.uploads()[0].url, '/admin/knowledge/files?key=existing-file');
  assert.equal(env.uploads()[0].body, files[0]);
  assert.match(env.get('feedback').textContent, /File replaced and indexed/);
});
