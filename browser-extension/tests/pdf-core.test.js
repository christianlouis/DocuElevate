// Run with: node --test browser-extension/tests/
const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const Pdf = require('../scripts/pdf-core.js');

const config = {
    autoSend: true,
    serverUrl: 'https://docs.example.com',
    apiToken: 'de_test',
    autoAllDomains: false,
    autoDomains: ['bank.example'],
};

test('recognises PDF content types', () => {
    assert.ok(Pdf.isPdfContentType('application/pdf'));
    assert.ok(Pdf.isPdfContentType('Application/PDF; charset=binary'));
    assert.ok(!Pdf.isPdfContentType('text/html'));
    assert.ok(!Pdf.isPdfContentType(undefined));
});

test('checks the PDF magic bytes', () => {
    assert.ok(Pdf.hasPdfMagic(new TextEncoder().encode('%PDF-1.7\n...')));
    assert.ok(Pdf.hasPdfMagic(new TextEncoder().encode('\n\n%PDF-1.4')));
    assert.ok(!Pdf.hasPdfMagic(new TextEncoder().encode('<html></html>')));
    assert.ok(!Pdf.hasPdfMagic(new Uint8Array(0)));
});

test('normalises and parses domain lists', () => {
    assert.equal(Pdf.normalizeDomain('https://Bank.Example/login'), 'bank.example');
    assert.equal(Pdf.normalizeDomain('*.bank.example'), 'bank.example');
    assert.equal(Pdf.normalizeDomain('bad domain!'), '');
    assert.deepEqual(Pdf.parseDomainList('a.example\nb.example, a.example\n\n'), ['a.example', 'b.example']);
});

test('matches subdomains but not look-alikes', () => {
    assert.ok(Pdf.hostMatchesDomains('bank.example', ['bank.example']));
    assert.ok(Pdf.hostMatchesDomains('portal.bank.example', ['bank.example']));
    assert.ok(!Pdf.hostMatchesDomains('evilbank.example', ['bank.example']));
    assert.ok(!Pdf.hostMatchesDomains('bank.example.evil.test', ['bank.example']));
});

test('auto mode is off unless enabled and configured', () => {
    const url = 'https://bank.example/statement.pdf';
    assert.equal(Pdf.shouldAutoSend(url, { ...config, autoSend: false }).send, false);
    assert.equal(Pdf.shouldAutoSend(url, { ...config, apiToken: '' }).send, false);
    assert.equal(Pdf.shouldAutoSend(url, config).send, true);
});

test('auto mode respects the domain list and the all-domains switch', () => {
    const other = 'https://shop.example/invoice.pdf';
    assert.equal(Pdf.shouldAutoSend(other, config).reason, 'domain-not-listed');
    assert.equal(Pdf.shouldAutoSend(other, { ...config, autoAllDomains: true }).send, true);
});

test('auto mode never re-sends PDFs from the DocuElevate server or non-http URLs', () => {
    const own = { ...config, autoAllDomains: true };
    assert.equal(Pdf.shouldAutoSend('https://docs.example.com/api/files/1/download', own).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSend('https://docs.example.com:8443/x.pdf', own).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSend('https://cdn.docs.example.com/x.pdf', own).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSend('https://example.com/x.pdf', own).send, true);
    // Even when the server's domain is on the auto list.
    assert.equal(
        Pdf.shouldAutoSend('https://docs.example.com/x.pdf', { ...config, autoDomains: ['example.com'] }).reason,
        'own-server',
    );
    assert.equal(Pdf.shouldAutoSend('file:///C:/scan.pdf', own).reason, 'scheme');
    assert.equal(Pdf.shouldAutoSend('blob:https://bank.example/123', own).reason, 'scheme');
});

test('builds safe PDF filenames', () => {
    assert.equal(Pdf.pdfFilename('https://x.example/a/Rechnung%202026.pdf'), 'Rechnung 2026.pdf');
    assert.equal(Pdf.pdfFilename('https://x.example/dl?id=1', 'attachment; filename="Kontoauszug.pdf"'), 'Kontoauszug.pdf');
    assert.equal(
        Pdf.pdfFilename('https://x.example/dl', "attachment; filename*=UTF-8''Gr%C3%BC%C3%9Fe.pdf"),
        'Grüße.pdf',
    );
    assert.equal(Pdf.pdfFilename('https://x.example/', null, 'My: Title'), 'My_ Title.pdf');
    assert.equal(Pdf.pdfFilename('https://x.example/', 'attachment; filename="../../etc/passwd"'), '.._.._etc_passwd.pdf');
});

test('hashes with SHA-256', async () => {
    const hash = await Pdf.sha256Hex(new TextEncoder().encode('abc'), webcrypto);
    assert.equal(hash, 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
});

test('remembers sent PDFs by URL or hash and caps the list', () => {
    let list = [];
    list = Pdf.rememberSent(list, { url: 'u1', hash: 'h1' });
    list = Pdf.rememberSent(list, { url: 'u2', hash: 'h1' });
    assert.equal(list.length, 1);
    assert.ok(Pdf.findSent(list, { hash: 'h1' }));
    assert.ok(Pdf.findSent(list, { url: 'u2' }));
    assert.equal(Pdf.findSent(list, { url: 'u1' }), null);
    for (let i = 0; i < Pdf.MAX_REMEMBERED + 10; i++) list = Pdf.rememberSent(list, { url: `u${i}`, hash: `x${i}` });
    assert.equal(list.length, Pdf.MAX_REMEMBERED);
});

test('builds host permission patterns', () => {
    assert.equal(Pdf.originPattern('https://Docs.Example.com:8443/api'), 'https://docs.example.com/*');
    assert.equal(Pdf.originPattern('file:///C:/x.pdf'), '');
    assert.equal(Pdf.originPattern('not a url'), '');
    assert.deepEqual(Pdf.autoPatterns({ autoDomains: ['bank.example'] }), ['*://bank.example/*', '*://*.bank.example/*']);
    assert.deepEqual(Pdf.autoPatterns({ autoAllDomains: true, autoDomains: ['x.example'] }), ['https://*/*', 'http://*/*']);
    assert.deepEqual(Pdf.autoPatterns({}), []);
});

test('the exclusion list wins over the allow list and over all sites', () => {
    const all = { ...config, autoAllDomains: true, autoExcludedDomains: ['shop.example'] };
    assert.equal(Pdf.shouldAutoSend('https://www.shop.example/a.pdf', all).reason, 'excluded');
    assert.equal(Pdf.shouldAutoSend('https://other.example/a.pdf', all).send, true);
    const listed = { ...config, autoDomains: ['bank.example'], autoExcludedDomains: ['ads.bank.example'] };
    assert.equal(Pdf.shouldAutoSend('https://ads.bank.example/a.pdf', listed).reason, 'excluded');
    assert.equal(Pdf.shouldAutoSend('https://bank.example/a.pdf', listed).send, true);
});

test('addHistory keeps newest first and caps the list', () => {
    let list = [];
    for (let i = 0; i < Pdf.MAX_HISTORY + 5; i++) list = Pdf.addHistory(list, { url: `https://a.example/${i}.pdf` });
    assert.equal(list.length, Pdf.MAX_HISTORY);
    assert.equal(list[0].url, `https://a.example/${Pdf.MAX_HISTORY + 4}.pdf`);
});

test('shouldAutoSendDownload checks URL and referrer, own server and exclusions', () => {
    const base = {
        autoSend: true, autoDownloads: true, serverUrl: 'https://docs.example.org', apiToken: 'de_x',
        autoDomains: ['bank.example'], autoExcludedDomains: ['spam.example'],
    };
    const item = (url, referrer, extra = {}) => ({ url, finalUrl: url, referrer, mime: 'application/pdf', filename: 'C:\\Users\\c\\Downloads\\a.pdf', ...extra });
    assert.equal(Pdf.shouldAutoSendDownload(item('https://bank.example/dl?id=1', ''), base).send, true);
    // Listed page, file served from a CDN on another host.
    assert.equal(Pdf.shouldAutoSendDownload(item('https://cdn.other.example/x', 'https://bank.example/postbox'), base).send, true);
    assert.equal(Pdf.shouldAutoSendDownload(item('https://cdn.other.example/x', 'https://news.example/'), base).reason, 'domain-not-listed');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://docs.example.org/api/files/1/download', ''), base).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://bank.example/x', 'https://docs.example.org/files'), base).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://bank.example/x', 'https://spam.example/'), base).reason, 'excluded');
    assert.equal(Pdf.shouldAutoSendDownload(item('blob:https://bank.example/uuid', ''), base).send, true);
    assert.equal(Pdf.shouldAutoSendDownload(item('blob:https://other.example/uuid', ''), base).send, false);
    assert.equal(Pdf.shouldAutoSendDownload(item('blob:https://docs.example.org/uuid', ''), { ...base, autoAllDomains: true }).reason, 'own-server');
    assert.equal(Pdf.shouldAutoSendDownload(item('blob:https://spam.example/uuid', ''), { ...base, autoAllDomains: true }).reason, 'excluded');
    assert.equal(Pdf.shouldAutoSendDownload(item('file:///tmp/a.pdf', 'https://bank.example/'), base).reason, 'not-refetchable');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://bank.example/x', '', { mime: 'text/csv', filename: 'a.csv' }), base).reason, 'not-pdf');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://bank.example/x', ''), { ...base, autoDownloads: false }).reason, 'downloads-off');
    assert.equal(Pdf.shouldAutoSendDownload(item('https://any.example/x', ''), { ...base, autoAllDomains: true }).send, true);
    assert.equal(Pdf.baseName('C:\\Users\\c\\Downloads\\Rechnung 12.pdf'), 'Rechnung 12.pdf');
});

test('pageBlobSites covers the allowed sites only while downloads are sent', () => {
    const cfg = {
        autoSend: true, autoDownloads: true, serverUrl: 'https://docs.example.org:8443', apiToken: 'de_x',
        autoDomains: ['bank.example'], autoExcludedDomains: ['spam.example'],
    };
    assert.deepEqual(Pdf.pageBlobSites(cfg), {
        matches: ['*://bank.example/*', '*://*.bank.example/*'],
        excludeMatches: ['https://docs.example.org/*', '*://spam.example/*', '*://*.spam.example/*'],
    });
    assert.deepEqual(Pdf.pageBlobSites({ ...cfg, autoDownloads: false }).matches, []);
    assert.deepEqual(Pdf.pageBlobSites({ ...cfg, autoSend: false }).matches, []);
});

test('documents go only to https servers, or to http inside the own network', () => {
    ['https://docs.example.com', 'http://localhost:8000', 'http://127.0.0.1', 'http://192.168.1.5:8000', 'http://10.0.0.2',
        'http://172.20.0.3', 'http://nas', 'http://nas.local', 'http://docs.fritz.box', 'http://[::1]:8000', 'http://[fd12::1]']
        .forEach((url) => assert.equal(Pdf.isSafeServer(url), true, url));
    ['http://docs.example.com', 'http://8.8.8.8', 'http://172.32.0.1', 'http://10.example.com', 'http://local.example.com',
        'http://[2001:db8::1]', 'ftp://nas', 'nas', '']
        .forEach((url) => assert.equal(Pdf.isSafeServer(url), false, url));
});
