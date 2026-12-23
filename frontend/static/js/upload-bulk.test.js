const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto');

// The texts come from the translation file, as in the page; German is checked here.
const texts = locale => Object.fromEntries(Object.entries(JSON.parse(fs.readFileSync(require('node:path').join(__dirname, `../../translations/${locale}.json`), 'utf8')))
  .filter(([key]) => key.startsWith('upload_queue.')).map(([key, value]) => [key.slice('upload_queue.'.length), value]));
const GERMAN = texts('de');

function helpers(overrides = {}) {
  const context = { window: { addEventListener() {}, uploadQueueTestMode: true }, navigator: {}, document: { getElementById() { return null; } }, console, crypto: { randomUUID: () => 'test-uuid', subtle: crypto.webcrypto.subtle }, WebSocket: class {}, location: { protocol: 'http:', host: 'localhost' }, setTimeout, clearTimeout, setInterval, clearInterval, ...overrides };
  vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname, 'upload-bulk.js'), 'utf8'), context);
  return { ...context.window.uploadQueueTestHelpers, Queue: context.window.PersistentBulkUploadQueue };
}

function controller(overrides = {}) {
  const messages = [];
  const { swResults = {}, onSW, ...contextOverrides } = overrides;
  const context = {
    AbortController, DOMException,
    self: { UPLOAD_CONTROLLER_TEST: true, postMessage(value) {
      messages.push(value);
      if (value.type === 'sw') {
        const respond = result => queueMicrotask(() => context.self.onmessage({ data: {
          type: 'swResponse', id: value.id, ok: true, result
        } }));
        if (onSW) onSW(value, respond);
        else respond(swResults[value.op] ?? true);
      }
    } },
    crypto: { randomUUID: (() => { let n = 0; return () => `id-${++n}`; })() },
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
    setTimeout, clearTimeout, setInterval, clearInterval, WebSocket: undefined,
    location: { protocol: 'http:', host: 'localhost' },
    importScripts(file) { vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname, file.replace('/static/js/', '')), 'utf8'), context); },
    ...contextOverrides
  };
  vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname, 'upload-controller-worker.js'), 'utf8'), context);
  context.GERMAN = GERMAN; vm.runInContext('config = { messages: GERMAN }', context);
  return { api: context.self.__uploadControllerTest, messages, worker: context.self };
}

function serviceWorker(rows = []) {
  const records = new Map(rows.map(row => [row.key, { ...row }]));
  function requestFor(tx, value) {
    tx.pending += 1;
    const request = { result: null, onsuccess: null };
    queueMicrotask(() => {
      request.result = value(); request.onsuccess?.({ target: request });
      tx.pending -= 1; tx.complete();
    });
    return request;
  }
  function makeStore(tx) {
    const matches = (row, query) => query?.type === 'only'
      ? row.principal === query.key[0] && row.batchId === query.key[1]
      : !query || (row.principal >= query.lower[0] && row.principal <= query.upper[0]);
    return {
      get(key) { return requestFor(tx, () => records.get(key)); },
      put(value) { records.set(value.key, { ...value }); },
      openCursor() {
        const keys = [...records.keys()];
        const request = { result: null, onsuccess: null }; let offset = 0; tx.pending += 1;
        const emit = () => {
          request.result = offset < keys.length ? {
            value: { ...records.get(keys[offset]) },
            update(value) { records.set(keys[offset], { ...value }); },
            continue() { offset += 1; queueMicrotask(emit); }
          } : null;
          request.onsuccess?.({ target: request });
          if (!request.result) { tx.pending -= 1; tx.complete(); }
        };
        queueMicrotask(emit); return request;
      },
      index() { return {
        getAll(query) { return requestFor(tx, () => [...records.values()].filter(row => matches(row, query)).map(row => ({ ...row }))); },
        openKeyCursor(query) {
          const keys = [...new Map([...records.values()].filter(row => row.batchId && matches(row, query)).map(row => [`${row.principal}\0${row.batchId}`, [row.principal, row.batchId]])).values()];
          const request = { result: null, onsuccess: null }; let offset = 0; tx.pending += 1;
          const emit = () => {
            request.result = offset < keys.length ? { key: keys[offset], continue() { offset += 1; queueMicrotask(emit); } } : null;
            request.onsuccess?.({ target: request });
            if (!request.result) { tx.pending -= 1; tx.complete(); }
          };
          queueMicrotask(emit); return request;
        }
      }; }
    };
  }
  const db = {
    objectStoreNames: { contains() { return true; } }, close() {},
    transaction() {
      const tx = { pending: 0, started: false, finished: false, oncomplete: null, onerror: null, onabort: null,
        objectStore() { return makeStore(tx); },
        complete() { if (!tx.started || tx.pending || tx.finished) return; tx.finished = true; queueMicrotask(() => tx.oncomplete?.()); }
      };
      return tx;
    }
  };
  const context = {
    Date, IDBKeyRange: { only(key) { return { type: 'only', key }; }, bound(lower, upper) { return { type: 'bound', lower, upper }; } },
    indexedDB: { open() { const request = { result: db, onupgradeneeded: null, onsuccess: null, onerror: null, transaction: { objectStore() { return makeStore({ pending: 0, complete() {} }); } } }; queueMicrotask(() => request.onsuccess?.({ target: request })); return request; } },
    self: { addEventListener() {} }
  };
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-queue-sw.js'), 'utf8');
  vm.runInNewContext(`${source}\nself.__handle = handle;`, context);
  const originalTransaction = db.transaction;
  db.transaction = (...args) => {
    const tx = originalTransaction(...args);
    queueMicrotask(() => { tx.started = true; tx.complete(); });
    return tx;
  };
  return { handle: context.self.__handle, records };
}

function modernAdapter(onServiceWorkerMessage) {
  class Element {
    constructor() { this.className = ''; this.textContent = ''; this.children = []; this.listeners = {}; this.attributes = {}; this.style = {}; this.classList = { values: new Set(['hidden']), add: value => this.classList.values.add(value), remove: value => this.classList.values.delete(value), toggle: (value, force) => { const next = force === undefined ? !this.classList.values.has(value) : Boolean(force); if (next) this.classList.values.add(value); else this.classList.values.delete(value); return next; }, contains: value => this.classList.values.has(value) }; }
    addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
    dispatch(type, event = {}) { for (const listener of this.listeners[type] || []) listener({ preventDefault() {}, ...event }); }
    replaceChildren(...children) { this.children = children; }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.children.push(child); return child; }
    setAttribute(name, value) { this.attributes[name] = value; }
    click() { this.dispatch('click'); }
  }
  const ids = ['globalUploadQueue', 'globalUploadQueueReopen', 'globalUploadQueueMinimize', 'globalUploadQueueClose', 'globalUploadQueueAddFiles', 'globalUploadQueueFileInput', 'globalUploadQueueDiagnosticsButton', 'globalUploadQueueDiagnosticsPanel', 'globalUploadQueueDiagnostics', 'globalUploadQueueSummary', 'globalUploadQueueNotice', 'globalUploadQueueProgress', 'globalUploadQueueRows', 'globalUploadQueueClear', 'globalUploadQueueActionFeedback', 'globalUploadQueueSkipped', 'globalUploadQueueSkippedRows', 'globalUploadQueueSkippedTitle', 'globalUploadQueueClearSkipped'];
  const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
  const listeners = {};
  const workers = [];
  class FakeWorker { constructor(url) { this.url = url; this.messages = []; workers.push(this); } postMessage(message) { this.messages.push(message); } emit(data) { this.onmessage({ data }); } }
  const serviceWorkerMessages = [];
  const serviceWorkerController = { postMessage(message, ports) {
    serviceWorkerMessages.push(message);
    Promise.resolve(onServiceWorkerMessage?.(message) ?? (message.op === 'clearState' ? { protocol: 2, generation: 0 } : undefined)).then(
      result => ports?.[0]?.postMessage({ ok: true, result }),
      error => ports?.[0]?.postMessage({ ok: false, error: String(error) })
    );
  } };
  const context = {
    window: { uploadConfig: { concurrency: 3, messages: GERMAN }, confirm: () => true, addEventListener(type, listener) { listeners[type] = listener; } },
    document: { getElementById(id) { return elements[id] || null; }, createElement() { return new Element(); } },
    navigator: { serviceWorker: { controller: serviceWorkerController, async register() { return { active: { state: 'activated' } }; }, ready: Promise.resolve() }, storage: { async persist() { return true; }, async persisted() { return true; }, async estimate() { return { usage: 1024, quota: 4096 }; } } },
    Worker: FakeWorker, crypto: { randomUUID: (() => { let id = 0; return () => `adapter-${++id}`; })() }, console, setTimeout, clearTimeout, MessageChannel: require('node:worker_threads').MessageChannel,
  };
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-bulk.js'), 'utf8');
  vm.runInNewContext(source, context);
  return { ...context, elements, listeners, workers, serviceWorkerMessages, runAgain() { vm.runInNewContext(source, context); } };
}

const flush = () => new Promise(resolve => setImmediate(resolve));

test('modern adapter keeps an empty restored queue hidden, honors minimize, and localizes rows', async () => {
  const adapter = modernAdapter();
  adapter.listeners.DOMContentLoaded();
  for (let i = 0; i < 5; i++) await flush();
  const worker = adapter.workers[0];
  assert.equal(worker.url, '/static/js/upload-controller-worker.js?v=upload-i18n-1');
  assert.ok(worker.messages.some(message => message.type === 'init'));
  worker.emit({ type: 'status', message: 'Queue wiederhergestellt.', restored: true, queue: [], total: 0, complete: 0 });
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), true);
  worker.emit({ type: 'status', message: 'Queue wiederhergestellt.', restored: true, queue: [{ name: 'scan.pdf', state: 'needs_files' }], total: 1, needsFiles: 1, complete: 0 });
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), false);
  assert.match(adapter.elements.globalUploadQueueSummary.textContent, /1 insgesamt/);
  assert.match(adapter.elements.globalUploadQueueRows.children[0].textContent, /Originaldatei erneut auswählen/);
  adapter.elements.globalUploadQueueMinimize.dispatch('click');
  worker.emit({ type: 'status', message: 'Upload-Queue aktualisiert.', queue: [{ name: 'scan.pdf', state: 'needs_files' }], total: 1, needsFiles: 1, complete: 0 });
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), true);
  worker.emit({ type: 'status', message: 'Queue wiederhergestellt.', restored: true, queue: [{ name: 'scan.pdf', state: 'needs_files' }], total: 1, needsFiles: 1, complete: 0 });
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), true);
  worker.emit({ type: 'status', message: '1 Datei zur Upload-Queue hinzugefügt.', added: true, queue: [{ name: 'scan.pdf', state: 'needs_files' }], total: 2, needsFiles: 1, complete: 0 });
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), false);
  const reselected = { name: 'scan.pdf', type: 'application/pdf', size: 2, lastModified: 1 };
  adapter.elements.globalUploadQueueFileInput.files = [reselected];
  adapter.elements.globalUploadQueueFileInput.dispatch('change', { target: adapter.elements.globalUploadQueueFileInput });
  for (let i = 0; i < 3; i++) await flush();
  assert.ok(worker.messages.some(message => message.type === 'add' && message.files[0] === reselected));
});

test('modern adapter exposes a manual diagnostic GUI even when the queue is empty', async () => {
  const adapter = modernAdapter();
  adapter.elements.globalUploadQueueDiagnosticsButton.dispatch('click');
  for (let i = 0; i < 4; i++) await flush();
  assert.equal(adapter.elements.globalUploadQueue.classList.contains('hidden'), false);
  assert.equal(adapter.elements.globalUploadQueueDiagnosticsPanel.classList.contains('hidden'), false);
  assert.equal(adapter.elements.globalUploadQueueDiagnosticsButton.attributes['aria-expanded'], 'true');
  const diagnosticText = adapter.elements.globalUploadQueueDiagnostics.children.map(child => child.textContent).join(' ');
  assert.match(diagnosticText, /Service Worker/);
  assert.match(diagnosticText, /Upload-Worker/);
  assert.match(diagnosticText, /Dauerhafter Speicher/);
});

test('modern adapter wires the durable local queue clear action', async () => {
  const adapter = modernAdapter();
  adapter.elements.globalUploadQueueClear.dispatch('click');
  for (let i = 0; i < 8; i++) await flush();
  assert.equal(adapter.workers[0].messages.at(-1)?.action, 'clearQueue');
});

test('modern adapter starts one controller even if the base script is accidentally included twice', () => {
  const adapter = modernAdapter();
  adapter.runAgain();
  assert.equal(adapter.workers.length, 1);
  assert.equal(adapter.elements.globalUploadQueueMinimize.listeners.click.length, 1);
});

test('adapter precheck skips unsupported files before worker add and forwards explicit override', async () => {
  const adapter = modernAdapter();
  adapter.window.uploadConfig = { messages: GERMAN,
    allowedExtensions: ['.pdf', '.jpg', '.png', '.gif'],
    allowedMimeTypes: ['application/pdf', 'image/jpeg', 'image/png', 'image/gif'],
    maxFileSize: 10,
  };
  const unsupported = { name: 'archive.zip', type: 'application/zip', size: 2 };
  const missingSuffix = { name: 'scan', type: 'application/pdf', size: 2 };
  const oversized = { name: 'large.pdf', type: 'application/pdf', size: 11 };
  await adapter.window.processFiles([unsupported, missingSuffix, oversized]);
  for (let i = 0; i < 6; i++) await flush();
  assert.equal(adapter.workers[0].messages.some(message => message.type === 'add'), false);
  assert.equal(adapter.elements.globalUploadQueueSkippedTitle.textContent, 'Übersprungen (3)');
  assert.equal(adapter.elements.globalUploadQueueSkippedRows.children.length, 3);
  assert.deepEqual(adapter.elements.globalUploadQueueSkippedRows.children[2].children[1].children.map(button => button.textContent), ['Entfernen']);

  const accepted = { name: 'photo.JPG', type: 'image/jpg', size: 2 };
  await adapter.window.processFiles([accepted]);
  for (let i = 0; i < 6; i++) await flush();
  assert.ok(adapter.workers[0].messages.some(message => message.type === 'add' && message.files[0] === accepted));

  const override = { name: 'unknown.bin', type: 'application/octet-stream', size: 2 };
  await adapter.window.processFiles([override], { tryAnyway: true });
  for (let i = 0; i < 6; i++) await flush();
  assert.ok(adapter.workers[0].messages.some(message => message.type === 'add' && message.tryAnyway === true && message.files[0] === override));
  adapter.elements.globalUploadQueueSkippedRows.children[0].children[1].children[1].click();
  assert.equal(adapter.elements.globalUploadQueueSkippedTitle.textContent, 'Übersprungen (2)');
  adapter.elements.globalUploadQueueClearSkipped.click();
  assert.equal(adapter.elements.globalUploadQueueSkipped.classList.contains('hidden'), true);
});

test('a disabled converter skips Office files without offering or accepting an override', async () => {
  const adapter = modernAdapter();
  const reason = 'translated conversion error';
  adapter.window.uploadConfig = { messages: GERMAN,
    allowedExtensions: ['.pdf', '.jpg'],
    allowedMimeTypes: ['application/pdf', 'image/jpeg'],
    conversionExtensions: ['.docx'],
    conversionMimeTypes: ['application/msword'],
    conversionRequired: reason,
  };
  const doc = { name: 'contract.DOCX', type: 'application/octet-stream', size: 2 };
  const renamed = { name: 'report.pdf', type: 'application/MSWord; charset=utf-8', size: 2 };
  await adapter.window.processFiles([doc, renamed]);
  const rows = adapter.elements.globalUploadQueueSkippedRows.children;
  assert.equal(rows.length, 2);
  for (const row of rows) {
    assert.ok(row.children[0].includes(reason));
    assert.equal(row.children[1].children.length, 1);
    assert.equal(row.children[1].children[0].textContent, 'Entfernen');
  }
  await adapter.window.processFiles([doc], { tryAnyway: true });
  assert.equal(adapter.workers[0].messages.some(message => message.type === 'add'), false);

  const pdf = { name: 'report.pdf', type: 'application/pdf', size: 2 };
  const image = { name: 'scan.jpg', type: 'image/jpeg', size: 2 };
  await adapter.window.processFiles([doc, pdf, image]);
  const added = adapter.workers[0].messages.find(message => message.type === 'add');
  assert.deepEqual(Array.from(added.files), [pdf, image]);
});

test('legacy adapter warns once per batch if the global queue fails to load', () => {
  const alerts = [];
  const context = {
    window: {
      escapeHtml: String,
      alert: message => alerts.push(message),
      uploadConfig: {
        conversionExtensions: ['.docx'],
        conversionMimeTypes: ['application/msword'],
        conversionRequired: 'translated conversion error',
      },
    },
    document: { createElement: () => ({ querySelector: () => ({}) }) },
  };
  vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname, 'upload.js'), 'utf8'), context);
  const doc = { name: 'contract.DOCX', type: 'application/octet-stream', size: 2 };
  context.processFiles([doc, { name: 'report.pdf', type: 'application/msword', size: 2 }]);
  assert.deepEqual(alerts, ['translated conversion error']);
  context.window.uploadConfig = {};
  assert.equal(context._uploadTypeError(doc), null);
});

test('clearing the queue cancels a selection awaiting controller startup', async () => {
  let release;
  const handshake = new Promise(resolve => { release = resolve; });
  const adapter = modernAdapter(message => message.op === 'clearState' ? handshake : undefined);
  const pending = adapter.window.processFiles([{ name: 'scan.pdf', type: 'application/pdf', size: 1 }]);
  adapter.elements.globalUploadQueueClear.click();
  release({ protocol: 2, generation: 0 });
  await pending;
  for (let i = 0; i < 6; i++) await flush();
  assert.equal(adapter.workers[0].messages.some(message => message.type === 'add'), false);
  assert.ok(adapter.workers[0].messages.some(message => message.action === 'clearQueue'));
});

test('adapter waits for the updated service worker to activate before restoring or clearing', async () => {
  const adapter = modernAdapter();
  let changed;
  const installing = { state: 'installing', addEventListener(type, listener) { changed = listener; }, removeEventListener() {} };
  const registration = { installing, active: { postMessage() { throw new Error('old worker must not receive new operations'); } } };
  adapter.navigator.serviceWorker.register = async () => registration;
  adapter.elements.globalUploadQueueClear.dispatch('click');
  for (let i = 0; i < 3; i++) await flush();
  assert.equal(adapter.workers[0].messages.length, 0);
  registration.active = adapter.navigator.serviceWorker.controller;
  installing.state = 'activated'; changed();
  for (let i = 0; i < 8; i++) await flush();
  assert.ok(adapter.workers[0].messages.some(message => message.type === 'init'));
  assert.ok(adapter.workers[0].messages.some(message => message.action === 'clearQueue'));
});

test('adapter reports an incompatible worker instead of leaving an action busy or pretending it succeeded', async () => {
  const adapter = modernAdapter(message => message.op === 'clearState' ? { protocol: 1 } : undefined);
  adapter.elements.globalUploadQueueClear.dispatch('click');
  for (let i = 0; i < 8; i++) await flush();
  assert.equal(adapter.workers[0].messages.some(message => message.type === 'action'), false);
  assert.equal(adapter.elements.globalUploadQueueClear.disabled, false);
  assert.match(adapter.elements.globalUploadQueueActionFeedback.textContent, /Aktion nicht ausgeführt/);
});

test('a late status cannot replace a newer empty queue snapshot', () => {
  const adapter = modernAdapter();
  adapter.workers[0].emit({ type: 'status', revision: 2, total: 0, queue: [] });
  adapter.workers[0].emit({ type: 'status', revision: 1, total: 96, queue: [{ name: 'old.pdf', state: 'accepted' }] });
  assert.match(adapter.elements.globalUploadQueueSummary.textContent, /^0 insgesamt/);
  assert.equal(adapter.elements.globalUploadQueueRows.children.length, 0);
});

test('controller reports a valid 6000-file drop before delayed restore or batch API work', () => {
  let holdRestore;
  const { worker, messages } = controller({ onSW(message, respond) {
    if (message.op === 'listBatches') { holdRestore = respond; return; }
    respond(true);
  } });
  worker.onmessage({ data: { type: 'init', config: { messages: GERMAN, maxFileSize: 1024 }, owner: 'test-owner' } });
  worker.onmessage({ data: { type: 'add', files: Array.from({ length: 6000 }, (_, index) => ({ name: `${index}.pdf`, type: 'application/pdf', size: 1, lastModified: index })) } });
  const immediate = messages.find(message => message.type === 'status' && /hinzugefügt/.test(message.message));
  assert.equal(immediate.total, 6000);
  assert.equal(immediate.diagnostics.phase, 'neue Dateien werden eingeordnet');
  assert.ok(holdRestore, 'restore is intentionally held before any batch API request');
});

test('templates load the legacy page adapter before the global worker adapter exactly once', () => {
  const base = fs.readFileSync(require('node:path').join(__dirname, '../../templates/base.html'), 'utf8');
  const upload = fs.readFileSync(require('node:path').join(__dirname, '../../templates/upload.html'), 'utf8');
  const files = fs.readFileSync(require('node:path').join(__dirname, '../../templates/files.html'), 'utf8');
  assert.ok(base.indexOf('{% block scripts %}') < base.indexOf('/static/js/upload-bulk.js'));
  assert.equal((base.match(/upload-bulk\.js/g) || []).length, 1);
  assert.ok(upload.indexOf('/static/js/upload.js') >= 0 && !upload.includes('/static/js/upload-bulk.js'));
  assert.ok(files.indexOf('/static/js/upload.js') >= 0 && !files.includes('/static/js/upload-bulk.js'));
  assert.match(base, /globalUploadQueueDiagnosticsButton/);
  assert.match(base, /globalUploadQueueAddFiles/);
  assert.match(base, /globalUploadQueueFileInput/);
});

test('preflight windows cover every item without an oversized request', () => {
  const { windows } = helpers();
  const items = Array.from({ length: 405 }, (_, i) => i);
  const result = windows(items);
  assert.deepEqual(Array.from(result, (w) => w.length), [200, 200, 5]);
  assert.deepEqual(Array.from(result.flat()), items);
});

test('controller status sends only visible rows plus aggregates', () => {
  const { api, messages } = controller();
  api.state().queue.push(...Array.from({ length: 150 }, (_, index) => ({ key: String(index), state: index < 10 ? 'accepted' : 'queued', fileId: index < 10 ? index : undefined })));
  api.status('running');
  const update = messages.at(-1);
  assert.equal(update.queue.length, 100);
  assert.equal(update.total, 150);
  assert.equal(update.accepted, 10);
});

test('controller ignores hostile or unknown action names', () => {
  const { worker, messages } = controller();
  for (const action of ['constructor', 'toString', '__proto__', 'unknown']) {
    assert.doesNotThrow(() => worker.onmessage({ data: { type: 'action', action } }));
  }
  assert.deepEqual(messages, []);
});

test('controller exposes disjoint queue counters and archives only terminal local rows', async () => {
  const operations = [];
  const { api, worker } = controller({ swResults: { listBatches: [] }, onSW(message, respond) { operations.push(message); respond(message.op === 'listBatches' ? [] : ['done', 'duplicate']); } });
  worker.onmessage({ data: { type: 'init', config: { messages: GERMAN }, owner: 'test-owner' } });
  await new Promise(resolve => setImmediate(resolve));
  api.state().queue.push(
    { key: 'waiting', state: 'accepted', fileId: 1 },
    { key: 'processing', state: 'processing', fileId: 2 },
    { key: 'done', state: 'complete', fileId: 3 },
    { key: 'duplicate', state: 'duplicate', fileId: 3 },
    { key: 'needs', state: 'needs_files' },
    { key: 'failed', state: 'failed' }
  );
  assert.equal(JSON.stringify(api.classify(api.state().queue)), JSON.stringify({ needsFiles: 1, ready: 0, uploading: 0, waiting: 1, processing: 1, complete: 1, duplicate: 1, failed: 1, accepted: 4 }));
  await api.archiveEligible();
  assert.deepEqual(Array.from(api.state().queue, item => item.key), ['waiting', 'processing', 'needs', 'failed']);
  assert.equal(operations.at(-1).op, 'archiveMany');
  assert.equal(operations.at(-1).kind, 'completed');
});

test('completed archive kind survives the controller, adapter, and service-worker handoff', async () => {
  const operations = [];
  const { api, worker: controllerWorker } = controller({ onSW(message, respond) { operations.push(message); respond(message.op === 'listBatches' ? [] : ['done']); } });
  controllerWorker.onmessage({ data: { type: 'init', config: { messages: GERMAN }, owner: 'test-owner' } });
  await flush();
  api.state().queue.push({ key: 'done', state: 'complete', fileId: 9 });
  await api.archiveEligible();
  const durable = serviceWorker([{ key: 'done', principal: 'single-user', batchId: 'batch-a', state: 'complete', fileId: 9 }]);
  const adapter = modernAdapter(message => durable.handle(message));
  adapter.listeners.DOMContentLoaded();
  for (let i = 0; i < 3; i++) await flush();
  const worker = adapter.workers[0];
  worker.emit({ ...operations.at(-1), type: 'sw', id: 'archive-roundtrip' });
  for (let i = 0; i < 3; i++) await flush();
  assert.equal(adapter.serviceWorkerMessages.find(message => message.op === 'archiveMany').kind, 'completed');
  assert.deepEqual(Array.from(worker.messages.at(-1).result), ['done']);
  assert.ok(durable.records.get('done').archivedAt);
});

test('retry keeps server-accepted failures untouched and reselects local failures', async () => {
  const { api, worker } = controller({ swResults: { listBatches: [], putMany: true } });
  worker.onmessage({ data: { type: 'init', config: { messages: GERMAN }, owner: 'test-owner' } });
  await new Promise(resolve => setImmediate(resolve));
  api.state().queue.push(
    { key: 'server-failed', batchId: 'b1', state: 'failed', fileId: 44, error: 'OCR failed' },
    { key: 'local-missing', batchId: 'b2', state: 'failed', error: 'network failed' }
  );
  await api.retryFailed();
  const queue = api.state().queue;
  assert.equal(queue.find(item => item.key === 'server-failed').state, 'failed');
  assert.equal(queue.find(item => item.key === 'server-failed').error, 'OCR failed');
  assert.equal(queue.find(item => item.key === 'local-missing').state, 'needs_files');
});

test('controller dedup prefers an admitted leader and handles 429 retry-after', async () => {
  let attempts = 0;
  const responses = [
    { ok: false, status: 429, headers: { get: () => '0' } },
    { ok: true, status: 200, json: async () => ({ ok: true }) }
  ];
  const { api } = controller({ fetch: async () => { attempts += 1; return responses.shift(); } });
  const items = [{ key: 'needs', sha256: 'same', state: 'queued' }, { key: 'accepted', sha256: 'same', state: 'accepted', fileId: 7 }];
  api.dedup(items);
  assert.equal(items[0].duplicateOf, 'accepted');
  await api.api('/api/test');
  assert.equal(attempts, 2);
});

test('controller capacity selection honors both slots and byte headroom', () => {
  const { api } = controller();
  const selected = api.selectReady([
    { key: 'too-big', state: 'queued', file: {}, size: 11, sha256: 'a'.repeat(64) },
    { key: 'fits', state: 'queued', file: {}, size: 5, sha256: 'b'.repeat(64) },
    { key: 'next', state: 'queued', file: {}, size: 5, sha256: 'c'.repeat(64) }
  ], { slots: 2, max_bytes: 10 });
  assert.deepEqual(Array.from(selected, item => item.key), ['fits', 'next']);
  const fitted = api.selectReady([
    { key: 'first', state: 'queued', file: {}, size: 8, sha256: 'a'.repeat(64) },
    { key: 'second', state: 'queued', file: {}, size: 5, sha256: 'b'.repeat(64) }
  ], { slots: 2, max_bytes: 10 });
  assert.deepEqual(Array.from(fitted, item => item.key), ['first']);
});

test('durable reconciliation cannot erase a freshly computed hash', async () => {
  const hash = 'a'.repeat(64);
  const { api } = controller({ swResults: { snapshot: [{ key: 'local', batchId: 'batch-race', state: 'queued', sha256: undefined }] } });
  const item = { key: 'local', batchId: 'batch-race', state: 'queued', file: {}, size: 1, sha256: hash };
  api.state().queue.push(item);
  await api.reconcileDurable('batch-race');
  assert.equal(item.sha256, hash);
  assert.equal(Array.from(api.selectReady([item], { slots: 1, max_bytes: 10 }), entry => entry.key).join(','), 'local');
});

test('refresh during a hashing window preserves hashes and explicit overrides through upload', async () => {
  let finishSecond, inspections = 0;
  const posted = [];
  const rows = ['first', 'second'].map(key => ({ key, batchId: 'race', state: 'queued', sha256: undefined, tryAnyway: false }));
  const { api, worker } = controller({
    swResults: { snapshot: rows },
    FormData: class { constructor() { this.fields = {}; } append(key, value) { this.fields[key] = value; } },
    fetch: async (url, options) => {
      if (url === '/api/uploads/files') posted.push(options.body.fields);
      return { ok: true, status: 200, json: async () => url.includes('/capacity') ? { slots: 2, max_bytes: 10 } : url.includes('/preflight') ? { files: [] } : { file_id: posted.length, state: 'accepted' } };
    },
  });
  worker.inspectUploadFile = async () => ++inspections === 1
    ? { sha256: 'a'.repeat(64), mime: 'application/pdf' }
    : new Promise(resolve => { finishSecond = resolve; });
  const items = rows.map(row => ({ ...row, file: { type: 'application/pdf' }, size: 1, tryAnyway: true }));
  api.state().queue.push(...items);
  const processing = api.processBatch(items);
  for (let i = 0; i < 10 && !finishSecond; i++) await flush();
  assert.equal(typeof finishSecond, 'function');
  await api.reconcileDurable('race');
  finishSecond({ sha256: 'b'.repeat(64), mime: 'application/pdf' });
  await processing;
  assert.equal(posted.length, 2);
  assert.deepEqual(posted.map(body => body.sha256), ['a'.repeat(64), 'b'.repeat(64)]);
  assert.ok(posted.every(body => body.client_id && body.inspect_content === 'true'));
});

test('send repairs missing hashes and never posts incomplete or failed metadata', async () => {
  for (const scenario of ['repair', 'inspection-throws', 'no-file', 'no-client-id', 'late-corruption']) {
    const posted = [];
    const item = { key: scenario === 'no-client-id' ? '' : scenario, batchId: 'guard', state: 'queued', size: 1, file: scenario === 'no-file' ? null : {}, sha256: scenario === 'late-corruption' || scenario === 'no-client-id' ? 'c'.repeat(64) : undefined };
    const { api, worker } = controller({
      onSW(message, respond) {
        if (scenario === 'late-corruption' && message.op === 'putMany' && item.state === 'uploading') item.sha256 = undefined;
        respond(true);
      },
      FormData: class { constructor() { this.fields = {}; } append(key, value) { this.fields[key] = value; } },
      fetch: async (_url, options) => { posted.push(options.body.fields); return { ok: true, status: 202, json: async () => ({ file_id: 1, state: 'accepted' }) }; },
    });
    worker.inspectUploadFile = async () => {
      if (scenario === 'inspection-throws') throw new Error('Unreadable file');
      return { sha256: 'd'.repeat(64), mime: 'application/pdf' };
    };
    api.state().queue.push(item);
    const sent = await api.send(item);
    assert.equal(sent, scenario === 'repair', scenario);
    assert.equal(posted.length, scenario === 'repair' ? 1 : 0, scenario);
    assert.equal(item.state, scenario === 'repair' ? 'accepted' : scenario === 'no-file' ? 'needs_files' : 'failed', scenario);
    if (posted.length) assert.equal(posted[0].sha256, 'd'.repeat(64));
    assert.equal(api.state().activeUploads, 0, scenario);
  }
});

test('controller restore reconciles accepted server files before marking missing bytes', async () => {
  const { api } = controller({
    swResults: {
      listBatches: ['batch-1'],
      snapshot: [{ key: 'client-1', batchId: 'batch-1', name: 'invoice.pdf', size: 12, state: 'queued' }],
      putMany: true
    },
    fetch: async url => {
      if (url.includes('/api/uploads/capacity')) return { ok: true, status: 200, json: async () => ({ slots: 1, max_bytes: 100, processing: { status: 'healthy' } }) };
      assert.match(url, /\/api\/uploads\/batches\/batch-1/);
      return { ok: true, status: 200, json: async () => ({ items: [{ client_id: 'client-1', file_id: 91, state: 'accepted' }], next_cursor: null }) };
    }
  });
  await api.restore();
  // Local restore is deliberately usable before the network is available;
  // this explicit refresh verifies the later server reconciliation.
  assert.equal(api.state().queue[0].state, 'needs_files');
  await api.refreshPending();
  const item = api.state().queue[0];
  assert.equal(item.fileId, 91);
  assert.equal(item.state, 'accepted');
});

test('controller restore follows every snapshot cursor and keeps terminal failures terminal', async () => {
  const urls = [];
  const { api } = controller({
    swResults: {
      listBatches: ['batch-1'],
      snapshot: [
        { key: 'first', batchId: 'batch-1', name: 'a.pdf', size: 1, state: 'queued' },
        { key: 'second', batchId: 'batch-1', name: 'b.pdf', size: 1, state: 'queued' },
        { key: 'invalid', batchId: 'batch-1', name: 'bad.pdf', size: 1, state: 'failed' }
      ],
      putMany: true
    },
    fetch: async url => {
      urls.push(url);
      if (url.includes('/api/uploads/capacity')) return { ok: true, status: 200, json: async () => ({ slots: 1, max_bytes: 100 }) };
      return { ok: true, status: 200, json: async () => urls.length === 1
        ? { items: [{ client_id: 'first', file_id: 1, state: 'accepted' }], next_cursor: 101 }
        : { items: [{ client_id: 'second', file_id: 2, state: 'accepted' }], next_cursor: null } };
    }
  });
  await api.restore();
  assert.equal(api.state().queue.length, 3);
  await api.refreshPending();
  const queue = api.state().queue;
  assert.match(urls[1], /cursor=101/);
  assert.equal(queue.find(item => item.key === 'first').fileId, 1);
  assert.equal(queue.find(item => item.key === 'second').fileId, 2);
  assert.equal(queue.find(item => item.key === 'invalid').state, 'failed');
});

test('controller import executes the shared preflight inspector and receives its hash result', async () => {
  const { api } = controller();
  const bytes = new TextEncoder().encode('abc');
  const file = { name: 'x.txt', type: 'text/plain', size: bytes.length, slice(start, end) { return { arrayBuffer: async () => bytes.slice(start, end).buffer }; } };
  const result = await api.inspect({ id: 'hash', file, name: file.name, mime: file.type });
  assert.equal(result.sha256, 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
  assert.equal(result.mime, 'text/plain');
});

test('controller accepts a second drop while the first batch upload is pending', async () => {
  class Body { constructor() { this.values = {}; } append(key, value) { this.values[key] = value; } }
  const uploads = [];
  let releaseFirst;
  const response = (fileId) => ({ ok: true, status: 202, json: async () => ({ file_id: fileId, state: 'accepted' }) });
  const { api, worker, messages } = controller({
    FormData: Body,
    swResults: { listBatches: [], putMany: true, lease: true, release: true },
    fetch: async (url, options = {}) => {
      if (url === '/api/uploads/batches') return { ok: true, status: 201, json: async () => ({ batch_id: `batch-${uploads.length + 1}` }) };
      if (url === '/api/uploads/preflight') {
        const files = JSON.parse(options.body).files;
        return { ok: true, status: 200, json: async () => ({ files: files.map(file => ({ client_id: file.client_id, state: 'new' })) }) };
      }
      if (url.startsWith('/api/uploads/capacity')) return { ok: true, status: 200, json: async () => ({ slots: 1, max_bytes: 100 }) };
      if (url === '/api/uploads/files') {
        const name = options.body.values.file.name; uploads.push(name);
        if (name === 'first.pdf') {
          return new Promise(resolve => { releaseFirst = () => resolve(response(1)); });
        }
        return response(2);
      }
      throw new Error(`Unexpected request ${url}`);
    }
  });
  const file = name => {
    const bytes = new TextEncoder().encode(`%PDF-${name}`);
    return { name, type: 'application/pdf', size: bytes.length, lastModified: 1, slice(start, end) { return { arrayBuffer: async () => bytes.slice(start, end).buffer }; } };
  };
  async function waitFor(condition) {
    for (let attempt = 0; attempt < 50; attempt++) {
      if (condition()) return;
      await new Promise(resolve => setImmediate(resolve));
    }
    assert.fail(`controller did not reach expected state: ${messages.map(message => message.message).filter(Boolean).join('; ')}`);
  }
  try {
    worker.onmessage({ data: { type: 'init', config: { messages: GERMAN, concurrency: 2 }, owner: 'test-owner' } });
    await new Promise(resolve => setImmediate(resolve));
    worker.onmessage({ data: { type: 'add', files: [file('first.pdf')] } });
    await waitFor(() => releaseFirst);
    worker.onmessage({ data: { type: 'add', files: [file('second.pdf')] } });
    await waitFor(() => uploads.includes('second.pdf'));
    assert.deepEqual(uploads, ['first.pdf', 'second.pdf']);
    assert.equal(api.state().queue.length, 2);
    assert.equal(api.state().queue.find(item => item.name === 'second.pdf').fileId, 2);
    assert.equal(api.state().queue.find(item => item.name === 'first.pdf').fileId, undefined);
    releaseFirst();
    for (let attempt = 0; attempt < 20 && api.state().queue.some(item => !item.fileId); attempt++) await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(Array.from(api.state().queue, item => [item.name, item.fileId]), [['first.pdf', 1], ['second.pdf', 2]]);
  } finally {
    releaseFirst?.();
    await new Promise(resolve => setImmediate(resolve));
  }
});

test('controller reselects only unaccepted recovered entries and retains duplicate signatures', () => {
  const { api } = controller();
  api.state().queue.push(
    { key: 'accepted', batchId: 'batch-a', name: 'same.pdf', size: 3, lastModified: 1, state: 'accepted', fileId: 91 },
    { key: 'server-failed', batchId: 'batch-a', name: 'same.pdf', size: 3, lastModified: 1, state: 'failed', fileId: 92 },
    { key: 'waiting-a', batchId: 'batch-a', name: 'same.pdf', size: 3, lastModified: 1, state: 'needs_files' },
    { key: 'waiting-b', batchId: 'batch-a', name: 'same.pdf', size: 3, lastModified: 1, state: 'needs_files' }
  );
  const file = { name: 'same.pdf', size: 3, lastModified: 1, type: 'application/pdf', slice() { return { arrayBuffer: async () => new Uint8Array().buffer }; } };
  const { matched, fresh } = api.matchPendingFiles([file, file]);
  const queue = api.state().queue;
  assert.equal(fresh.length, 0);
  assert.deepEqual(Array.from(matched, item => item.key), ['waiting-a', 'waiting-b']);
  assert.equal(queue[0].state, 'accepted');
  assert.equal(queue[0].fileId, 91);
  assert.equal(queue[1].state, 'failed');
  assert.equal(queue[1].fileId, 92);
  assert.equal(queue[2].file, file);
  assert.equal(queue[3].file, file);
});

test('zero server capacity is preserved as a pause signal', () => {
  const { slots } = helpers();
  assert.equal(slots({ slots: 0 }), 0);
  assert.equal(slots({ slots: 2 }), 2);
});

test('preflight duplicate states suppress byte upload', () => {
  const applyPreflightResults = helpers().applyPreflightResults;
  const item = {key: 'client-1', state: 'queued'};
  applyPreflightResults([item], {
    files: [{client_id: 'client-1', state: 'duplicate', file_id: 'server-77'}]
  });
  assert.equal(item.state, 'duplicate');
  assert.equal(item.fileId, 'server-77');
});

test('preflight worker hashes data across chunk boundaries', async () => {
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-preflight-worker.js'), 'utf8');
  let result;
  const context = { self: { postMessage(value) { result = value; } }, Uint8Array, Uint32Array, DataView, TextEncoder, setTimeout };
  vm.runInNewContext(source, context);
  const bytes = new TextEncoder().encode('abc');
  const file = { name: 'x.txt', type: 'text/plain', size: bytes.length, slice(start, end) { return { arrayBuffer: async () => bytes.slice(start, end).buffer }; } };
  await context.self.onmessage({ data: { id: 'hash', file, name: file.name, mime: file.type } });
  assert.equal(result.sha256, 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
});

test('preflight worker hashes a vector larger than one megabyte', async () => {
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-preflight-worker.js'), 'utf8');
  let result;
  const context = { self: { postMessage(value) { result = value; } }, Uint8Array, Uint32Array, DataView, TextEncoder, setTimeout };
  vm.runInNewContext(source, context);
  const bytes = Buffer.alloc(1_048_579, 0x61);
  const file = { name: 'large.bin', type: 'application/octet-stream', size: bytes.length, slice(start, end) { return { arrayBuffer: async () => bytes.subarray(start, end).buffer.slice(bytes.byteOffset + start, bytes.byteOffset + Math.min(end, bytes.length)) }; } };
  await context.self.onmessage({ data: { id: 'large', file, name: file.name, mime: file.type } });
  assert.equal(result.sha256, crypto.createHash('sha256').update(bytes).digest('hex'));
});

test('reuses one long-lived preflight worker for multiple files', async () => {
  let created = 0;
  class FakeWorker {
    constructor() { created += 1; }
    postMessage(message) { queueMicrotask(() => this.onmessage({ data: { id: message.id, sha256: message.id, mime: 'text/plain' } })); }
    terminate() {}
  }
  const { digest } = helpers({ Worker: FakeWorker });
  const file = { name: 'x.txt', type: 'text/plain', size: 0 };
  await digest({ key: 'one', file });
  await digest({ key: 'two', file });
  assert.equal(created, 1);
});

test('accepts a drop while another upload is running instead of blocking or replacing the queue', async () => {
  const { Queue } = helpers({ _isAcceptedFile: () => true, MAX_FILE_SIZE: 10_000 });
  const queue = new Queue(null, null); queue.running = true;
  const file = { name: 'later.pdf', size: 3, lastModified: 1 };
  await queue.enqueue([file]);
  assert.equal(queue.pendingAdds.length, 1);
  assert.equal(queue.pendingAdds[0].files[0], file);
  assert.equal(queue.running, true);
});

test('reselect reconciliation preserves batch and client identities', () => {
  const { matchReselected } = helpers();
  const saved = [{ key: 'client-a', batchId: 'batch-1', name: 'a.pdf', size: 12, lastModified: 7 }];
  const matched = matchReselected(saved, [{ name: 'a.pdf', size: 12, lastModified: 7 }]);
  assert.equal(matched[0].key, 'client-a');
  assert.equal(matched[0].batchId, 'batch-1');
});

test('local SHA map marks later content duplicates before upload', () => {
  const { deduplicate } = helpers();
  const result = deduplicate([{ key: 'a', sha256: 'x', state: 'queued', file: {} }, { key: 'b', sha256: 'x', state: 'queued', file: {} }, { key: 'c', sha256: 'y', state: 'queued', file: {} }]);
  assert.equal(result[1].state, 'queued'); // Only mark accepted after the leader has a server ID.
  assert.equal(result[1].duplicateOf, 'a');
  assert.equal(result[2].state, 'queued');
  result[0].fileId = 77; deduplicate(result);
  assert.equal(result[1].state, 'duplicate');
  assert.equal(result[1].fileId, 77);
});

test('deduplicates 40000 identical files linearly with admitted leader preference', () => {
  const { deduplicate } = helpers();
  const items = Array.from({ length: 40000 }, (_, index) => ({
    key: `client-${index}`, sha256: 'same-content', state: 'queued',
    ...(index === 0 ? { state: 'needs_files' } : {}),
    ...(index === 1 ? { file: {} } : {}),
    ...(index === 2 ? { fileId: 9042 } : {})
  }));
  const result = deduplicate(items);
  assert.equal(result[0].state, 'duplicate');
  assert.equal(result[0].duplicateOf, 'client-2');
  assert.equal(result[1].duplicateOf, 'client-2');
  assert.equal(result[2].state, 'queued');
  assert.equal(result[2].fileId, 9042);
  assert.equal(result[39999].duplicateOf, 'client-2');
});

test('capacity zero pauses and a WebSocket-style update resumes bounded work', () => {
  const { selectReady } = helpers();
  const queue = [{ key: 'accepted', file: {size: 5}, fileId: 77, sha256: 'old', state: 'queued' }, { key: 'a', file: {size: 5}, sha256: 'a', state: 'queued' }, { key: 'b', file: {size: 5}, sha256: 'b', state: 'queued' }];
  assert.equal(selectReady(queue, { slots: 0 }).length, 0);
  assert.deepEqual(Array.from(selectReady(queue, { slots: 1, max_bytes: 5 }), x => x.key), ['a']);
});

test('deduplication can be disabled while preserving upload candidates', () => {
  const { deduplicate } = helpers({ window: { uploadConfig: { enableDeduplication: false }, addEventListener() {} } });
  const result = deduplicate([{ key: 'a', sha256: 'x', state: 'queued', file: {} }, { key: 'b', sha256: 'x', state: 'queued', file: {} }]);
  assert.equal(result[0].duplicateOf, undefined);
  assert.equal(result[1].duplicateOf, undefined);
});

test('truncated WebSocket snapshots trigger one coalesced REST refresh', async () => {
  let socket;
  class FakeWebSocket { static OPEN = 1; constructor() { socket = this; this.readyState = 1; } close() {} send() {} }
  const { Queue } = helpers({ WebSocket: FakeWebSocket });
  const queue = new Queue(null, null); queue.batchId = 'batch'; let refreshes = 0; let inFlight;
  queue.refresh = () => inFlight || (inFlight = new Promise(resolve => { refreshes += 1; setImmediate(() => { inFlight = null; resolve(); }); }));
  queue.connectEvents(); socket.onopen(); socket.onmessage({ data: JSON.stringify({ snapshot: { items: [], truncated: true } }) });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(refreshes, 1);
  socket.onclose();
  clearTimeout(queue.wsTimer);
});

test('worker reports file read errors instead of leaving a pending hash', async () => {
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-preflight-worker.js'), 'utf8');
  let result;
  const context = { self: { postMessage(value) { result = value; } }, Uint8Array, Uint32Array, DataView, TextEncoder, setTimeout };
  vm.runInNewContext(source, context);
  const file = { name: 'broken.bin', type: '', size: 3, slice() { return { arrayBuffer: async () => { throw new Error('read failed'); } }; } };
  await context.self.onmessage({ data: { id: 'broken', file, name: file.name, mime: '' } });
  assert.equal(result.id, 'broken');
  assert.match(result.error, /read failed/);
});


test('REST reconciliation follows server cursors rather than repeating the first page', async () => {
  const urls = [];
  const pages = [{ items: [{client_id: 'first'}], next_cursor: 203 }, { items: [{client_id: 'second'}], next_cursor: null }, { slots: 0, max_bytes: 0 }];
  const { Queue } = helpers({ fetch: async url => { urls.push(url); return { ok: true, json: async () => pages.shift() }; } });
  const queue = new Queue(null, null); queue.batchId = 'batch';
  const ids = []; queue.reconcile = async items => ids.push(...items.map(item => item.client_id));
  await queue.refresh();
  assert.deepEqual(ids, ['first', 'second']);
  assert.match(urls[1], /cursor=203/);
  assert.equal(queue.capacity.slots, 0);
});

test('a lost HTTP acceptance response retries the same client identity and commits its file id', async () => {
  const { MessageChannel } = require('node:worker_threads');
  const requests = [], operations = [];
  class Body { constructor() { this.values = {}; } append(key, value) { this.values[key] = value; } }
  const { Queue } = helpers({ MessageChannel, FormData: Body,
    navigator: { serviceWorker: { controller: { postMessage(message, ports) {
      operations.push(message); ports[0].postMessage({ ok: true, result: true }); ports[0].close();
    } } } },
    fetch: async (url, options) => {
      requests.push(options.body.values);
      if (requests.length === 1) throw new Error('lost response');
      return {ok: true, json: async () => ({file_id: 91, state: 'accepted'})};
    }
  });
  const queue = new Queue(null, null); queue.batchId = 'stable-batch';
  const item = {key: 'stable-client', file: {}, sha256: 'abc', name: 'invoice.pdf', state: 'queued'};
  assert.equal(await queue.send(item), true);
  assert.equal(requests.length, 2);
  assert.equal(requests[0].client_id, requests[1].client_id);
  assert.equal(requests[1].batch_id, 'stable-batch');
  assert.equal(item.fileId, 91);
  assert.ok(operations.some(op => op.op === 'putMany' && op.items[0].fileId === 91));
  assert.equal(operations.at(-1).op, 'release');
});

test('controller records upload progress, inspection failures, response details, and stale snapshots', async () => {
  class Body { append() {} }
  const operations = [];
  const { api, messages } = controller({ FormData: Body, onSW(message, respond) {
    operations.push(message);
    if (message.op === 'lease') return respond(true);
    if (message.op === 'snapshot') {
      const snapshots = {
        'batch-a': [{ key: 'uploading', batchId: 'batch-a', state: 'accepted', fileId: 7 }],
        'batch-b': [{ key: 'broken', batchId: 'batch-b', state: 'failed' }],
        missing: [{ key: 'accepted', batchId: 'missing', state: 'accepted', fileId: 8 }]
      };
      return respond(snapshots[message.batchId] || []);
    }
    respond(true);
  }, fetch: async (url) => {
    if (url === '/api/uploads/files') return { ok: true, status: 202, json: async () => ({ file_id: 7, state: 'accepted' }) };
    if (url.includes('/batches/')) return { ok: false, status: 400, json: async () => ({ detail: 'batch no longer exists' }) };
    return { ok: true, status: 200, json: async () => ({}) };
  } });
  const uploaded = { key: 'uploading', batchId: 'batch-a', file: {}, name: 'a.pdf', sha256: 'a', state: 'queued' };
  assert.equal(await api.send(uploaded), true);
  assert.ok(operations.some(operation => operation.op === 'putMany' && operation.items[0].state === 'uploading'));
  await assert.rejects(api.api('/api/uploads/batches/batch-a'), /batch no longer exists/);

  const broken = { key: 'broken', batchId: 'batch-b', name: 'broken.pdf', file: { name: 'broken.pdf', type: '', size: 1, slice() { return { arrayBuffer: async () => { throw new Error('cannot inspect'); } }; } }, size: 1, state: 'queued' };
  api.state().queue.push(broken);
  await api.processBatch([broken]);
  assert.equal(broken.state, 'failed');
  assert.match(broken.error, /cannot inspect/);

  api.state().queue.push({ key: 'accepted', batchId: 'missing', state: 'accepted', fileId: 8 });
  await assert.rejects(api.refreshPending(), /batch no longer exists/);
  const refreshStatus = messages.at(-1);
  assert.match(refreshStatus.message, /konnte nicht aktualisiert werden/);
  assert.match(refreshStatus.snapshotError, /batch no longer exists/);
  api.rememberCapacity('batch-a', { slots: 1, max_bytes: 10, processing: { status: 'stalled' } }, 'Server');
  api.status('capacity received');
  assert.equal(messages.at(-1).processingHealth.status, 'stalled');
});

test('a failed lease reconciles an archived row instead of spinning a stale queued upload', async () => {
  const { api } = controller({ onSW(message, respond) {
    if (message.op === 'lease') return respond(false);
    if (message.op === 'snapshot') return respond([]);
    respond(true);
  } });
  const stale = { key: 'archived-by-other-tab', batchId: 'batch-a', file: {}, sha256: 'a'.repeat(64), state: 'queued' };
  api.state().queue.push(stale);
  assert.equal(await api.send(stale), false);
  assert.equal(api.state().queue.length, 0);
  assert.equal(stale.state, 'archived');
});

test('periodic durable reconciliation removes another tab’s unsent archive without server status calls', async () => {
  const snapshots = [
    [{ key: 'unsent', batchId: 'local-batch', state: 'needs_files' }],
    []
  ];
  let fetches = 0, scheduled;
  const { api, worker } = controller({
    setTimeout(callback, delay) { scheduled = { callback, delay }; return 1; },
    onSW(message, respond) { return respond(message.op === 'snapshot' ? snapshots.shift() : true); },
    fetch: async () => { fetches += 1; throw new Error('all-unsent queues must not call the server'); }
  });
  api.state().queue.push({ key: 'unsent', batchId: 'local-batch', state: 'needs_files' });
  await api.refreshPending();
  assert.equal(api.state().queue.length, 1);
  await api.refreshPending();
  assert.equal(api.state().queue.length, 0);
  assert.equal(fetches, 0);
  api.state().queue.push({ key: 'another-unsent', batchId: 'local-batch', state: 'needs_files' });
  worker.location = { host: 'localhost' };
  api.scheduleRefresh();
  assert.equal(scheduled.delay, 15000);
});

test('status reads are bounded and mark processing health unknown when capacity is unavailable', async () => {
  let calls = 0;
  const { api, messages } = controller({
    setTimeout(callback) { queueMicrotask(callback); return 1; },
    onSW(message, respond) { return respond(message.op === 'snapshot' ? [{ key: 'accepted', batchId: 'batch-a', state: 'accepted', fileId: 1 }] : true); },
    fetch: async () => { calls += 1; return { ok: false, status: 503, headers: { get: () => null } }; }
  });
  api.state().queue.push({ key: 'accepted', batchId: 'batch-a', state: 'accepted', fileId: 1 });
  await assert.rejects(api.refreshPending(), /503/);
  assert.equal(calls, 3);
  const update = messages.at(-1);
  assert.equal(update.processingHealth.status, 'unknown');
  assert.match(update.snapshotError, /503/);
  assert.match(update.message, /konnte nicht aktualisiert werden/);
});

test('service worker archives only fixed contracts and preserves tombstone, lease, owner, and accepted-write invariants', async () => {
  const now = Date.now();
  const worker = serviceWorker([
    { key: 'complete', principal: 'owner-a', batchId: 'b', state: 'complete', fileId: 1 },
    { key: 'accepted', principal: 'owner-a', batchId: 'b', state: 'accepted', fileId: 101 },
    { key: 'server-failed', principal: 'owner-a', batchId: 'b', state: 'failed', fileId: 103 },
    { key: 'unsent', principal: 'owner-a', batchId: 'b', state: 'failed' },
    { key: 'leased', principal: 'owner-a', batchId: 'b', state: 'complete', fileId: 4, leaseOwner: 'other-tab', leaseUntil: now + 60_000 },
    { key: 'other-owner', principal: 'owner-b', batchId: 'b', state: 'complete', fileId: 5 }
  ]);
  const owner = { principal: 'owner-a' };
  assert.deepEqual(Array.from(await worker.handle({ ...owner, op: 'archiveMany', kind: 'completed', keys: ['complete', 'accepted', 'leased'] })), ['complete']);
  assert.deepEqual(Array.from(await worker.handle({ ...owner, op: 'archiveMany', kind: 'unsent', keys: ['unsent', 'server-failed'] })), ['unsent']);
  await assert.rejects(worker.handle({ ...owner, op: 'archiveMany', kind: 'anything', keys: ['accepted'] }), /Invalid archive kind/);
  assert.equal(await worker.handle({ ...owner, op: 'lease', key: 'complete', owner: 'late-tab' }), false);
  await worker.handle({ ...owner, op: 'putMany', items: [{ key: 'complete', batchId: 'b', state: 'queued' }] });
  assert.deepEqual(Object.keys(worker.records.get('complete')).sort(), ['archivedAt', 'key', 'principal', 'updatedAt']);
  assert.equal(await worker.handle({ principal: 'owner-b', op: 'lease', key: 'accepted', owner: 'other-owner' }), false);
  assert.equal(await worker.handle({ ...owner, op: 'lease', key: 'accepted', owner: 'owner-a' }), true);
  await worker.handle({ ...owner, op: 'putMany', items: [{ key: 'accepted', batchId: 'b', state: 'queued' }] });
  assert.equal(worker.records.get('accepted').fileId, 101);
  assert.equal(worker.records.get('accepted').state, 'accepted');
  assert.deepEqual(Array.from(await worker.handle({ ...owner, op: 'snapshot', batchId: 'b' }), row => row.key).sort(), ['accepted', 'leased', 'server-failed']);
});

test('legacy queued and interrupted uploads can be hidden without touching active leases or admitted files', async () => {
  const worker = serviceWorker([
    { key: 'legacy', principal: 'a', batchId: 'b', state: 'queued' },
    { key: 'interrupted', principal: 'a', batchId: 'b', state: 'uploading' },
    { key: 'active', principal: 'a', batchId: 'b', state: 'queued', leaseUntil: Date.now() + 60000, leaseOwner: 'other' },
    { key: 'admitted', principal: 'a', batchId: 'b', state: 'queued', fileId: 9 }
  ]);
  const archived = await worker.handle({ op: 'archiveMany', principal: 'a', kind: 'unsent', keys: ['legacy', 'interrupted', 'active', 'admitted'] });
  assert.deepEqual(Array.from(archived).sort(), ['interrupted', 'legacy']);
  assert.deepEqual(Array.from(await worker.handle({ op: 'snapshot', principal: 'a', batchId: 'b' }), item => item.key).sort(), ['active', 'admitted']);
});

test('clear is owner-scoped, fences late new keys, survives reload and allows a subsequent selection', async () => {
  const rows = Array.from({ length: 1000 }, (_, i) => ({ key: `a-${i}`, principal: 'a', batchId: 'b', state: i % 2 ? 'accepted' : 'queued', ...(i % 2 ? { fileId: i } : {}) }));
  rows.push({ key: 'private', principal: 'other', batchId: 'b', state: 'accepted', fileId: 1001 });
  const worker = serviceWorker(rows);
  const result = await worker.handle({ op: 'clearAll', principal: 'a', owner: 'tab-a' });
  assert.equal(result.count, 1000);
  assert.equal(result.generation, 1);
  assert.equal((await worker.handle({ op: 'clearState', principal: 'a' })).generation, 1);
  assert.equal((await worker.handle({ op: 'listBatches', principal: 'a' })).length, 0);
  const stale = await worker.handle({ op: 'putMany', principal: 'a', generation: 0, items: [{ key: 'late-batch-key', batchId: 'late', state: 'queued' }] });
  assert.equal(stale.ignored, true);
  assert.equal(worker.records.has('late-batch-key'), false);
  const fresh = await worker.handle({ op: 'putMany', principal: 'a', generation: 1, items: [{ key: 'new-selection', batchId: 'new', state: 'queued' }] });
  assert.equal(fresh.ignored, false);
  await worker.handle({ op: 'putMany', principal: 'a', generation: 1, items: [{ key: 'a-1', batchId: 'b', state: 'queued' }] });
  assert.equal((await worker.handle({ op: 'snapshot', principal: 'a', batchId: 'b' })).length, 0);
  assert.equal((await worker.handle({ op: 'snapshot', principal: 'a', batchId: 'new' })).length, 1);
  assert.equal(worker.records.get('private').fileId, 1001);
});

test('individual removal handles waiting and rejected entries and respects another tab’s active lease', async () => {
  const worker = serviceWorker([
    { key: 'waiting', principal: 'a', batchId: 'b', state: 'accepted', fileId: 1 },
    { key: 'rejected', principal: 'a', batchId: 'b', state: 'transfer_failed' },
    { key: 'mine', principal: 'a', batchId: 'b', state: 'uploading', leaseOwner: 'me', leaseUntil: Date.now() + 60000 },
    { key: 'theirs', principal: 'a', batchId: 'b', state: 'uploading', leaseOwner: 'other', leaseUntil: Date.now() + 60000 }
  ]);
  const result = await worker.handle({ op: 'archiveMany', principal: 'a', owner: 'me', kind: 'local', keys: ['waiting', 'rejected', 'mine', 'theirs'] });
  assert.deepEqual(Array.from(result).sort(), ['mine', 'rejected', 'waiting']);
  assert.equal(await worker.handle({ op: 'lease', principal: 'a', key: 'mine', owner: 'me' }), false);
});

test('service worker discovers durable batches when local pointers are missing and isolates owners', async () => {
  const rows = [
    { key: 'one', principal: 'owner-a', batchId: 'batch-1' },
    { key: 'two', principal: 'owner-a', batchId: 'batch-1' },
    { key: 'three', principal: 'owner-a', batchId: 'batch-2' },
    { key: 'other', principal: 'owner-b', batchId: 'private-batch' }
  ];
  function fakeIndexedDB() {
    const range = (lower, upper) => ({ lower, upper });
    class Tx {
      constructor(store) { this.store = store; this.pending = 0; this.oncomplete = null; }
      add() { this.pending += 1; }
      done() {
        this.pending -= 1;
        if (!this.pending) queueMicrotask(() => this.oncomplete?.());
      }
      objectStore() { return this.store; }
    }
    const inRange = (key, wanted) => !wanted || (key[0] >= wanted.lower[0] && key[0] <= wanted.upper[0]);
    const store = {
      indexNames: { contains() { return true; } },
      index() {
        return {
          openKeyCursor(wanted) {
            const tx = currentTx; const keys = [...new Map(rows.map(item => [item.principal, item.batchId])
              .map(key => [key.join('\0'), key])).values()]
              .filter(key => inRange(key, wanted)).sort((a, b) => a.join('\0').localeCompare(b.join('\0')));
            const request = { result: null, onsuccess: null }; let offset = 0;
            tx.add();
            const emit = () => {
              request.result = offset < keys.length ? { key: keys[offset], continue() { offset += 1; queueMicrotask(emit); } } : null;
              request.onsuccess?.({ target: request });
              if (!request.result) tx.done();
            };
            queueMicrotask(emit); return request;
          }
        };
      }
    };
    let currentTx;
    const db = {
      objectStoreNames: { contains() { return true; } },
      transaction() { currentTx = new Tx(store); return currentTx; },
      close() {}
    };
    return {
      indexedDB: { open() {
        const request = { result: db, transaction: { objectStore() { return store; } }, onupgradeneeded: null, onsuccess: null };
        queueMicrotask(() => { request.onupgradeneeded?.({ target: request }); queueMicrotask(() => request.onsuccess?.({ target: request })); });
        return request;
      } },
      IDBKeyRange: { bound: range }
    };
  }
  const source = fs.readFileSync(require('node:path').join(__dirname, 'upload-queue-sw.js'), 'utf8');
  const fake = fakeIndexedDB();
  const context = { ...fake, self: { addEventListener() {} }, Date };
  vm.runInNewContext(`${source}\nself.__handle = handle;`, context);
  assert.deepEqual(Array.from(await context.self.__handle({ op: 'listBatches', principal: 'owner-a' })), ['batch-1', 'batch-2']);
  assert.deepEqual(Array.from(await context.self.__handle({ op: 'listBatches', principal: 'owner-b' })), ['private-batch']);
});


test('every upload entry script parses before browser event handlers run', () => {
  for (const file of ['upload.js', 'upload-bulk.js', 'upload-preflight-worker.js', 'upload-queue-sw.js', 'upload-controller-worker.js']) {
    assert.doesNotThrow(() => new vm.Script(fs.readFileSync(require('node:path').join(__dirname, file), 'utf8'), {filename: file}));
  }
});

test('a stalled transfer leaves other slots available across preflight windows', async () => {
  let releaseSlow, reachedLast;
  const slow = new Promise(resolve => { releaseSlow = resolve; });
  const last = new Promise(resolve => { reachedLast = resolve; });
  const items = Array.from({ length: 9 }, (_, index) => ({
    key: 'item-' + index, batchId: 'stream', file: { index }, size: 1, state: 'queued'
  }));
  let inFlight = 0, peak = 0;
  const { api, worker } = controller({
    FormData: class { append(key, value) { this[key] = value; } },
    fetch: async (url, options) => {
      let payload = {};
      if (url.includes('/capacity')) payload = { slots: 2, max_bytes: 2 };
      if (url.endsWith('/files')) {
        peak = Math.max(peak, ++inFlight);
        const key = options.body.client_id;
        if (key === 'item-0') await slow;
        if (key === 'item-8') reachedLast();
        inFlight--;
        payload = { file_id: key, state: 'accepted' };
      }
      return { ok: true, status: 200, json: async () => payload };
    }
  });
  worker.inspectUploadFile = async ({ file }) => ({ sha256: String(file.index).repeat(64), mime: 'text/plain' });
  api.state().queue.push(...items);
  const processing = api.processBatch(items);
  let timer;
  try {
    await Promise.race([last, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('last upload waited for stalled transfer')), 2500);
    })]);
  } finally {
    clearTimeout(timer);
    releaseSlow();
    await processing;
  }
  assert.equal(peak, 2);
  assert.ok(items.every(item => item.state === 'accepted'));
});
