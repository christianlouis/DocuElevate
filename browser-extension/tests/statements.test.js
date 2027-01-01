// Run with: node --test browser-extension/tests/statements.test.js
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');

const Statements = require('../scripts/statement-core.js');

const PDF = new TextEncoder().encode('%PDF-1.7 statement');
const NOW = Date.parse('2026-12-05T10:00:00Z');
const step = {
    month: '2026-11', accountId: 7, name: 'Bank …1234', site: 'bank.example', openedAt: NOW - 60_000, state: 'open',
};
const download = (values = {}) => ({
    id: 1, state: 'complete', mime: 'application/pdf', filename: '/home/c/Downloads/Auszug.pdf',
    finalUrl: 'https://banking.bank.example/doc/1', referrer: 'https://banking.bank.example/postbox',
    startTime: new Date(NOW - 1000).toISOString(), ...values,
});

test('the month offered first is the previous one', () => {
    assert.equal(Statements.previousMonth(new Date(2026, 11, 5)), '2026-11');
    assert.equal(Statements.previousMonth(new Date(2026, 0, 31)), '2025-12');
});

test('only plain https pages are opened, and access is asked for that one bank', () => {
    assert.equal(Statements.pageUrl('javascript:alert(1)'), '');
    assert.equal(Statements.pageUrl('http://bank.example/'), '');
    assert.equal(Statements.siteOf('https://www.bank.example/login'), 'bank.example');
    assert.equal(Statements.siteOf('https://www.dkb.de/'), 'dkb.de');
    assert.equal(Statements.siteOf('https://online.bank.co.uk/x'), 'bank.co.uk');
    assert.deepEqual(Statements.stepAccess('bank.example'), {
        permissions: ['downloads'], origins: ['https://*.bank.example/*'],
    });
});

test('a download fits only an open step, the same bank, a PDF, and the time after opening', () => {
    const fits = (values, changed) => Statements.downloadFitsStep(download(values), { ...step, ...changed }, NOW);
    assert.equal(fits(), true);
    assert.equal(fits({ finalUrl: 'https://cdn.example.net/1', referrer: 'https://www.bank.example/' }), true);
    assert.equal(fits({ finalUrl: 'blob:https://www.bank.example/uuid', referrer: '' }), true);
    assert.equal(fits({ finalUrl: 'https://other.example/a.pdf', referrer: '' }), false);
    assert.equal(fits({ finalUrl: 'https://evilbank.example/a.pdf', referrer: '' }), false);
    assert.equal(fits({ mime: 'text/csv', filename: 'a.csv' }), false);
    assert.equal(fits({ startTime: new Date(NOW - 120_000).toISOString() }), false);
    assert.equal(fits({}, { state: 'sent' }), false);
    assert.equal(fits({}, { state: 'error' }), true);
    assert.equal(fits({}, { site: '' }), false);
    assert.equal(fits({}, { openedAt: NOW - Statements.STEP_MS - 1 }), false);
    assert.equal(Statements.downloadFitsStep(download(), null, NOW), false);
});

test('other missing documents become the same list, those with a stored page first', () => {
    const entry = (values) => ({ source: 'mail', title: 'Bill', sender: 'Power', period: '2026-11-30', url: '', hint: '', ...values });
    const rows = Statements.missingRows([
        entry({ key: 'mail:1:2026-11-30' }),
        entry({ key: 'statement:7:2026-11', source: 'statement', url: 'https://bank.example' }),
        entry({ key: 'mail:2:2026-11-30', url: 'http://power.example' }),
        entry({ key: 'payment:4', source: 'payment', title: 'Shop', sender: 'Shop', url: 'https://shop.example/bills' }),
        entry({ key: 'mail:3:2026-11-30', uploaded: true }),
    ]);
    assert.deepEqual(rows.map((row) => row.account_id),
        ['payment:4', 'mail:1:2026-11-30', 'mail:2:2026-11-30', 'mail:3:2026-11-30']);
    assert.equal(Statements.accountName(rows[0]), 'Shop');
    assert.equal(Statements.accountName(rows[1]), 'Bill Power');
    assert.equal(Statements.openAccounts(rows).length, 3);
    assert.equal(Statements.pageUrl(rows[2].source.url), ''); // only https pages are opened
    assert.deepEqual(Statements.missingRows(undefined), []);
});

// --- The service worker with a mocked browser and a mocked server -------------------------------

function area(data) {
    return {
        data,
        get: async (keys) => Object.fromEntries([].concat(keys).filter((k) => k in data).map((k) => [k, structuredClone(data[k])])),
        set: async (values) => { Object.assign(data, structuredClone(values)); },
        remove: async (keys) => { [].concat(keys).forEach((k) => delete data[k]); },
    };
}

/** Load background.js into its own context; returns the parts a test needs. */
function worker({ items, local = {}, stepValues = {}, uploadStatus = 200, busy = 0, blobs = null, listStatus = 200 }) {
    const calls = [];
    const notes = [];
    let onDownload;
    let onMessage;
    const nothing = { addListener() {} };
    const chrome = {
        storage: {
            local: area({ serverUrl: 'https://docs.example', apiToken: 'de_x', ...local }),
            session: area({ statementStep: { ...step, openedAt: Date.now() - 60_000, ...stepValues } }),
            sync: area({}),
            onChanged: nothing,
        },
        downloads: {
            onChanged: { addListener: (fn) => { onDownload = fn; } },
            search: async ({ id }) => items.filter((item) => item.id === id),
        },
        i18n: { getMessage: (key, subs = []) => [key, ...subs].join('|') },
        notifications: { create: (note) => notes.push(note) },
        permissions: { onAdded: nothing, contains: async () => true },
        tabs: { onUpdated: nothing, onRemoved: nothing, query: async () => (blobs ? [{ id: 5 }] : []) },
        scripting: { executeScript: async ({ args }) => [{ result: blobs[args[0]] || '' }] },
        runtime: { onInstalled: nothing, onStartup: nothing, onMessage: { addListener: (fn) => { onMessage = fn; } }, getURL: (file) => `chrome-extension://id/${file}` },
        contextMenus: { onClicked: nothing },
        commands: { onCommand: nothing },
    };
    const fetch = async (url, init = {}) => {
        calls.push({ url, method: init.method || 'GET', body: init.body, headers: init.headers });
        if (url.startsWith('https://docs.example/api/ui-upload')) {
            if (busy > 0) {
                busy -= 1;
                return new Response('{}', { status: 429, headers: { 'Retry-After': '0.01' } });
            }
            return new Response(JSON.stringify({ task_id: 't' }), { status: uploadStatus });
        }
        if (url === 'https://docs.example/api/missing') {
            const entries = [{ key: 'mail:3:2026-11-30', source: 'mail', title: 'Bill', sender: 'Power' }];
            return new Response(JSON.stringify({ entries }), { status: listStatus });
        }
        if (url.startsWith('https://docs.example/')) return new Response('{"state":"uploaded"}');
        if (url.startsWith('data:')) return globalThis.fetch(url);
        return new Response(PDF);
    };
    const context = vm.createContext({
        chrome, fetch, FormData, Blob, Response, URL, AbortController, TextEncoder, Uint8Array, crypto: webcrypto, console, clearTimeout, setInterval, clearInterval,
        setTimeout: (run, ms, ...args) => setTimeout(run, Math.min(ms, 10), ...args), // no long waits in tests
    });
    context.self = context;
    const scripts = path.join(__dirname, '..', 'scripts');
    const load = (name) => vm.runInContext(fs.readFileSync(path.join(scripts, name), 'utf8'), context);
    context.importScripts = (...names) => names.forEach(load);
    load('background.js');
    return {
        calls, notes, chrome,
        toServer: () => calls.filter((c) => c.url.startsWith('https://docs.example/')),
        send: (message) => new Promise((resolve) => { onMessage(message, { url: 'chrome-extension://id/popup/popup.html' }, resolve); }),
        finish: async (...ids) => {
            ids.forEach((id) => onDownload({ id, state: { current: 'complete' } }));
            await new Promise((resolve) => { setTimeout(resolve, 50); });
        },
    };
}

const fresh = (values = {}) => download({ startTime: new Date().toISOString(), ...values });

test('a downloaded statement is uploaded once and linked to the account of the open step', async () => {
    // Automatic sending is on as well: the statement must still go out only once.
    const w = worker({
        items: [fresh(), fresh({ id: 2 })],
        local: { autoSend: true, autoDownloads: true, autoDomains: ['bank.example'] },
    });
    await w.finish(1);
    const [upload, link] = w.toServer();
    assert.equal(w.toServer().length, 2);
    assert.equal(upload.url, 'https://docs.example/api/ui-upload');
    assert.equal(upload.headers.Authorization, 'Bearer de_x');
    assert.equal(link.url, 'https://docs.example/api/receipt-months/2026-11/accounts/7');
    assert.equal(link.method, 'PUT');
    const hash = Buffer.from(await webcrypto.subtle.digest('SHA-256', PDF)).toString('hex');
    assert.deepEqual(JSON.parse(link.body), { upload_hash: hash });
    assert.equal(w.chrome.storage.session.data.statementStep.state, 'sent');

    // The same file again: the step is done, and automatic sending knows the file.
    await w.finish(2);
    assert.equal(w.toServer().length, 2);
});

test('another missing document is uploaded and ticks its own entry off', async () => {
    const w = worker({ items: [fresh()], stepValues: { month: Statements.OTHER, accountId: 'mail:3:2026-11-30' } });
    await w.finish(1);
    const [upload, tick] = w.toServer();
    assert.equal(w.toServer().length, 2);
    assert.equal(upload.url, 'https://docs.example/api/ui-upload');
    assert.deepEqual([tick.method, tick.url], ['PUT', 'https://docs.example/api/missing/file']);
    const hash = Buffer.from(await webcrypto.subtle.digest('SHA-256', PDF)).toString('hex');
    assert.deepEqual(JSON.parse(tick.body), { key: 'mail:3:2026-11-30', upload_hash: hash });
    assert.equal(w.chrome.storage.session.data.statementStep.state, 'sent');
});

test('the popup gets the list, and a plain reason when the token or the server is too old', async () => {
    for (const [status, expected] of [[200, null], [403, 'missingNotAllowed'], [404, 'missingNotThere'], [401, 'errorAuth']]) {
        const w = worker({ items: [], listStatus: status });
        const reply = await w.send({ type: 'LIST_MISSING' });
        assert.equal(w.toServer()[0].url, 'https://docs.example/api/missing');
        assert.equal(reply.success, !expected);
        if (expected) assert.equal(reply.error, expected);
        else assert.equal(reply.data[0].account_id, 'mail:3:2026-11-30');
    }
});

test('two downloads that finish together give one statement', async () => {
    const w = worker({ items: [fresh(), fresh({ id: 2 })] });
    await w.finish(1, 2);
    assert.equal(w.toServer().length, 2);
});

test('a failed upload is shown, links nothing and keeps the step open', async () => {
    const w = worker({ items: [fresh()], uploadStatus: 500 });
    await w.finish(1);
    assert.equal(w.toServer().length, 1);
    const saved = w.chrome.storage.session.data.statementStep;
    assert.equal(saved.state, 'error');
    assert.ok(Statements.stepWaits(saved, Date.now()));
    assert.equal(w.notes.length, 1);
});

test('a PDF the page built itself is not fetched; the popup asks for the file', async () => {
    const w = worker({ items: [fresh({ finalUrl: 'blob:https://www.bank.example/uuid' })] });
    await w.finish(1);
    assert.equal(w.calls.length, 0);
    assert.equal(w.chrome.storage.session.data.statementStep.error, 'errorDownloadNotRefetchable');
});

test('without an open step a download is left alone', async () => {
    const w = worker({ items: [fresh()], stepValues: { state: 'sent' } });
    await w.finish(1);
    assert.equal(w.calls.length, 0);
});

// --- Many downloads at once, and PDFs the page built itself -------------------------------------

const AUTO = { autoSend: true, autoDownloads: true, autoDomains: ['bank.example'] };
const noStep = { state: 'sent' };
const pageBlob = (n) => `data:application/pdf;base64,${Buffer.from(`%PDF-1.7 ${n}`).toString('base64')}`;

test('many PDFs built by the page are all sent, with one notification whose icon has a full address', async () => {
    const ids = [1, 2, 3, 4, 5];
    const url = (id) => `blob:https://www.bank.example/${id}`;
    const w = worker({
        items: ids.map((id) => fresh({ id, finalUrl: url(id), referrer: '', filename: `C:\\Downloads\\INV_${id}.pdf` })),
        blobs: Object.fromEntries(ids.map((id) => [url(id), pageBlob(id)])),
        local: AUTO, stepValues: noStep, busy: 2,
    });
    await w.finish(...ids);
    const names = w.toServer().map((c) => c.body.get('file').name);
    assert.deepEqual([...new Set(names)], ids.map((id) => `INV_${id}.pdf`));
    assert.equal(names.length, 7); // two were refused as too many and sent again
    assert.equal(w.chrome.storage.local.data.sent.length, 5);
    assert.deepEqual(w.notes.map((n) => [n.title, n.message]), [['notifyAutoSentTitle', 'notifyManySent|5']]);
    assert.equal(w.notes[0].iconUrl, 'chrome-extension://id/icons/icon128.png');
});

test('a page-built PDF that is gone is reported by name in the history', async () => {
    const w = worker({
        items: [fresh({ finalUrl: 'blob:https://www.bank.example/1', referrer: '' })], local: AUTO, stepValues: noStep,
    });
    await w.finish(1);
    assert.equal(w.toServer().length, 0);
    const [entry] = w.chrome.storage.local.data.history;
    assert.deepEqual([entry.filename, entry.error], ['Auszug.pdf', 'errorDownloadNotRefetchable']);
    assert.equal(w.notes.length, 1);
});

test('the store text names every permission of the manifest, and no bank is in it', () => {
    const base = path.join(__dirname, '..');
    const manifest = JSON.parse(fs.readFileSync(path.join(base, 'manifest.json'), 'utf8'));
    const store = fs.readFileSync(path.join(base, 'CHROMEWEBSTORE.md'), 'utf8');
    [...manifest.permissions, ...manifest.optional_permissions].forEach((name) => {
        assert.match(store, new RegExp(`^- (Optional )?\`${name}\``, 'm'), name);
    });
    assert.deepEqual(manifest.optional_host_permissions, ['https://*/*', 'http://*/*']);
    assert.equal(manifest.host_permissions, undefined);
    assert.equal(manifest.content_scripts, undefined);
});
