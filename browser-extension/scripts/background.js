// Background service worker for the DocuElevate browser extension.
//
// Features:
// - Send the PDF in the current tab (popup button, keyboard shortcut, context menu)
// - Optionally send every PDF you open automatically (opt-in, domain filter, duplicate guard)
// - "Fetch statements": send the PDF downloaded from the bank page that is open for one account
// - Send a link or page URL so the DocuElevate server downloads it

importScripts('pdf-core.js', 'statement-core.js', 'page-snapshot.js');

const Pdf = self.DocuElevatePdf;
const Statements = self.DocuElevateStatements;
const CONFIG_KEYS = ['serverUrl', 'apiToken', 'autoSend', 'autoAllDomains', 'autoDomains', 'autoExcludedDomains', 'autoDownloads'];
const inFlight = new Set();
const MAX_UPLOAD_WAITS = 5;

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

/** Load settings. The API token stays in local storage and is never synced. */
async function loadConfig() {
    const local = await chrome.storage.local.get(CONFIG_KEYS);
    if (!local.serverUrl) {
        // Version 1.1 kept the server URL in sync storage.
        const synced = await chrome.storage.sync.get(['serverUrl']);
        if (synced.serverUrl) local.serverUrl = synced.serverUrl;
    }
    local.autoDomains = Array.isArray(local.autoDomains) ? local.autoDomains : [];
    local.autoExcludedDomains = Array.isArray(local.autoExcludedDomains) ? local.autoExcludedDomains : [];
    return local;
}

function apiUrl(config, path) {
    if (!Pdf.isSafeServer(config.serverUrl)) throw new Error(chrome.i18n.getMessage('errorInsecureServer'));
    return config.serverUrl.replace(/\/+$/, '') + path;
}

function authHeaders(config) {
    return config.apiToken ? { Authorization: `Bearer ${config.apiToken}` } : {};
}

async function errorFromResponse(response) {
    let detail = '';
    try {
        const body = await response.json();
        detail = typeof body.detail === 'string' ? body.detail : '';
    } catch (e) {
        detail = '';
    }
    if (response.status === 401 || response.status === 403) {
        return new Error(chrome.i18n.getMessage('errorAuth'));
    }
    return new Error(detail || `HTTP ${response.status}`);
}

/** fetch() to the DocuElevate server with a readable error when its host access is missing. */
async function serverFetch(url, init) {
    try {
        return await fetch(url, init);
    } catch (e) {
        const granted = await chrome.permissions.contains({ origins: [Pdf.originPattern(url)] }).catch(() => false);
        throw new Error(chrome.i18n.getMessage(granted ? 'errorServerUnreachable' : 'errorServerAccess'));
    }
}

/** Ask for access to one site. Must run as the first await of a user-gesture handler. */
async function requestOrigin(url) {
    const pattern = Pdf.originPattern(url);
    if (!pattern) return false;
    try {
        return await chrome.permissions.request({ origins: [pattern] });
    } catch (e) {
        return false;
    }
}

function notify(titleKey, message) {
    // A relative iconUrl is resolved against this script's folder, so the full address is needed.
    Promise.resolve(chrome.notifications.create({
        type: 'basic',
        iconUrl: chrome.runtime.getURL('icons/icon128.png'),
        title: chrome.i18n.getMessage(titleKey),
        message: String(message).slice(0, 250),
    })).catch(() => {});
}

// ---------------------------------------------------------------------------
// Sending PDFs
// ---------------------------------------------------------------------------

/** Runs inside the page: the content of one blob: URL as a data: URL, or '' if it is gone. */
async function readBlobInPage(url) {
    const kept = window[Symbol.for('docuelevate.pdfBlobs')];
    try {
        const blob = (kept && kept.get(url)) || await (await fetch(url)).blob();
        // Chrome hands script results over as one message of limited size.
        if (blob.size > 40 * 1024 * 1024) return '';
        return await new Promise((resolve) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = () => resolve('');
            reader.readAsDataURL(blob);
        });
    } catch (e) {
        return '';
    }
}

/** The bytes of a PDF that a page built itself (blob:), read from an open tab of that site. */
async function readPageBlob(url) {
    const pattern = Pdf.originPattern(Pdf.blobOrigin(url));
    const tabs = pattern ? await chrome.tabs.query({ url: pattern }).catch(() => []) : [];
    for (const tab of tabs) {
        const results = await chrome.scripting.executeScript({
            target: { tabId: tab.id, allFrames: true }, world: 'MAIN', func: readBlobInPage, args: [url],
        }).catch(() => []);
        const found = results.find((frame) => /^data:/.test(frame.result || ''));
        if (found) return (await fetch(found.result)).arrayBuffer();
    }
    throw new Error(chrome.i18n.getMessage('errorDownloadNotRefetchable'));
}

/** Download a PDF with the browser's own cookies; returns { buffer, filename }. */
async function fetchPdf(url, options = {}) {
    if (/^blob:/i.test(url)) {
        const buffer = await readPageBlob(url);
        if (!Pdf.hasPdfMagic(new Uint8Array(buffer))) throw new Error(chrome.i18n.getMessage('errorNotPdf'));
        return { buffer, filename: Pdf.pdfFilename('', null, options.filename) };
    }
    let download;
    try {
        download = await fetch(url, { credentials: 'include' });
    } catch (e) {
        // No host access: the tab was not activated by a click/shortcut and the site was never allowed.
        if (options.download) {
            let host = url;
            try { host = new URL(url).hostname; } catch (err) { /* keep url */ }
            throw new Error(chrome.i18n.getMessage('errorDownloadNoAccess', [host]));
        }
        throw new Error(chrome.i18n.getMessage('errorNoAccess'));
    }
    if (!download.ok) {
        throw new Error(chrome.i18n.getMessage('errorDownload', [String(download.status)]));
    }
    const buffer = await download.arrayBuffer();
    if (!Pdf.hasPdfMagic(new Uint8Array(buffer))) {
        throw new Error(chrome.i18n.getMessage('errorNotPdf'));
    }
    // For downloads, the server's name wins; the local name (maybe "x (1).pdf") is the fallback.
    const disposition = download.headers.get('content-disposition')
        || (options.filename ? `attachment; filename="${options.filename.replace(/"/g, '')}"` : null);
    return { buffer, filename: Pdf.pdfFilename(download.url || url, disposition, options.title) };
}

/**
 * Download a PDF with the browser's own cookies (so PDFs behind a login work)
 * and upload the bytes to DocuElevate.
 *
 * @param {string} url      The PDF URL
 * @param {object} options  { title, auto, download, filename, file }; *file* is a promise of what
 *                          fetchPdf() returns, when the caller had to read the PDF earlier
 * @returns {Promise<{status: string, filename: string}>}
 *          status is "sent", "duplicate" (server already has it) or "skipped" (sent before)
 */
async function sendPdf(url, options = {}) {
    const config = await loadConfig();
    if (!config.serverUrl || !config.apiToken) {
        throw new Error(chrome.i18n.getMessage('errorNotConfigured'));
    }
    if (inFlight.has(url)) return { status: 'skipped', filename: '' };
    inFlight.add(url);
    try {
        const { sent = [] } = await chrome.storage.local.get('sent');
        const { buffer, filename } = await (options.file || fetchPdf(url, options));
        const hash = await Pdf.sha256Hex(buffer);
        if (options.auto && Pdf.findSent(sent, { hash })) {
            await remember({ url, hash, filename });
            return { status: 'skipped', filename };
        }

        const form = new FormData();
        form.append('file', new Blob([buffer], { type: 'application/pdf' }), filename);
        const upload = () => serverFetch(apiUrl(config, '/api/ui-upload'), {
            method: 'POST',
            headers: authHeaders(config),
            body: form,
            credentials: 'omit',
        });
        let response = await upload();
        // The server takes a limited number of uploads per minute. Many downloads at once wait their turn.
        for (let tries = 0; options.download && response.status === 429 && tries < MAX_UPLOAD_WAITS; tries++) {
            const seconds = Number(response.headers.get('retry-after')) || 15;
            await new Promise((resolve) => { setTimeout(resolve, Math.min(seconds, 60) * 1000); });
            response = await upload();
        }
        if (!response.ok) throw await errorFromResponse(response);
        const result = await response.json().catch(() => ({}));

        await remember({ url, hash, filename });
        return { status: result.status === 'duplicate' ? 'duplicate' : 'sent', filename };
    } finally {
        inFlight.delete(url);
    }
}

async function remember(entry) {
    const { sent = [] } = await chrome.storage.local.get('sent');
    await chrome.storage.local.set({ sent: Pdf.rememberSent(sent, { ...entry, at: Date.now() }) });
}

// Serialise history writes so parallel sends do not overwrite each other.
let historyQueue = Promise.resolve();

/** Add one entry to the local upload history shown in the popup. Never stored anywhere else. */
function logHistory(entry) {
    historyQueue = historyQueue.then(async () => {
        const { history = [] } = await chrome.storage.local.get('history');
        await chrome.storage.local.set({ history: Pdf.addHistory(history, { at: Date.now(), ...entry }) });
    }).catch(() => {});
    return historyQueue;
}

/** Send a PDF, log it and, unless options.quiet is set, show a notification with the outcome. */
async function sendPdfAndNotify(url, options = {}) {
    const auto = Boolean(options.auto);
    try {
        const result = await sendPdf(url, options);
        if (result.status !== 'skipped') {
            await logHistory({ url, filename: result.filename, status: result.status, auto });
        }
        if (options.quiet) return result;
        if (result.status === 'sent') {
            notify(options.auto ? 'notifyAutoSentTitle' : 'notifySentTitle', result.filename);
        } else if (result.status === 'duplicate' && !options.auto) {
            notify('notifyDuplicateTitle', result.filename);
        }
        return result;
    } catch (error) {
        await logHistory({ url, filename: options.filename || '', status: 'error', error: error.message, auto });
        if (!options.quiet) notify('notifyErrorTitle', error.message);
        throw error;
    }
}

/** Ask the server to download a URL itself, and log the result. */
async function sendUrlAndLog(url, filename) {
    try {
        const result = await sendUrl(url, filename);
        await logHistory({ url, filename: filename || '', status: 'url', auto: false });
        return result;
    } catch (error) {
        await logHistory({ url, filename: filename || '', status: 'error', error: error.message, auto: false });
        throw error;
    }
}

// ---------------------------------------------------------------------------
// Sending a URL (server downloads it)
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Sending the whole page (server renders the HTML snapshot to PDF)
// ---------------------------------------------------------------------------

/** Filename for a page snapshot: page title, else host, as .html. */
function pageFilename(title, url) {
    let host = 'page';
    try { host = new URL(url).hostname; } catch (e) { /* keep default */ }
    const base = String(title || host).replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '_').trim().slice(0, 140) || host;
    return `${base}.html`;
}

/**
 * Snapshot the page in a tab and upload it as HTML; DocuElevate converts it to PDF.
 * Needs activeTab (a click on the icon, the shortcut or the context menu) and "scripting".
 */
async function sendPage(tab) {
    const config = await loadConfig();
    if (!config.serverUrl || !config.apiToken) {
        throw new Error(chrome.i18n.getMessage('errorNotConfigured'));
    }
    if (!tab || !/^https?:/.test(tab.url || '')) throw new Error(chrome.i18n.getMessage('errorPageNotSupported'));
    let snapshot;
    try {
        const [injection] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: snapshotPage });
        snapshot = injection && injection.result;
    } catch (e) {
        throw new Error(chrome.i18n.getMessage('errorNoAccess'));
    }
    if (!snapshot || !snapshot.html) throw new Error(chrome.i18n.getMessage('errorPageNotSupported'));

    const filename = pageFilename(snapshot.title || tab.title, snapshot.url || tab.url);
    const form = new FormData();
    form.append('file', new Blob([snapshot.html], { type: 'text/html' }), filename);
    const response = await serverFetch(apiUrl(config, '/api/ui-upload'), {
        method: 'POST',
        headers: authHeaders(config),
        body: form,
        credentials: 'omit',
    });
    if (!response.ok) throw await errorFromResponse(response);
    const result = await response.json().catch(() => ({}));
    return { status: result.status === 'duplicate' ? 'duplicate' : 'sent', filename };
}

async function sendPageAndNotify(tab) {
    const url = (tab && tab.url) || '';
    try {
        const result = await sendPage(tab);
        await logHistory({ url, filename: result.filename, status: result.status === 'duplicate' ? 'duplicate' : 'page', auto: false });
        notify(result.status === 'duplicate' ? 'notifyDuplicateTitle' : 'notifyPageSentTitle', result.filename);
        return result;
    } catch (error) {
        await logHistory({ url, filename: '', status: 'error', error: error.message, auto: false });
        notify('notifyErrorTitle', error.message);
        throw error;
    }
}

async function sendUrl(url, filename) {
    const config = await loadConfig();
    if (!config.serverUrl || !config.apiToken) {
        throw new Error(chrome.i18n.getMessage('errorNotConfigured'));
    }
    const response = await serverFetch(apiUrl(config, '/api/process-url'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders(config) },
        body: JSON.stringify({ url, filename: filename || null }),
        credentials: 'omit',
    });
    if (!response.ok) throw await errorFromResponse(response);
    return response.json();
}

// ---------------------------------------------------------------------------
// "Fetch missing documents": one account or letter at a time (#1631, #1951)
// ---------------------------------------------------------------------------

// Set before the first await, so two downloads that finish together cannot both be taken.
let stepBusy = false;

async function openStep() {
    const { statementStep } = await chrome.storage.session.get('statementStep');
    return statementStep || null;
}

/** The server as statement-core.js needs it. */
async function statementServer() {
    const config = await loadConfig();
    if (!config.serverUrl || !config.apiToken) throw new Error(chrome.i18n.getMessage('errorNotConfigured'));
    return {
        url: apiUrl(config, ''),
        token: config.apiToken,
        fetch: serverFetch,
        error: async (response) => (response
            ? errorFromResponse(response) : new Error(chrome.i18n.getMessage('errorNotPdf'))),
    };
}

/** Send the PDF at *url* as the document of the open step. The step keeps the outcome for the popup. */
async function sendStepPdf(step, url, options) {
    if (stepBusy) return null;
    stepBusy = true;
    const save = (values) => chrome.storage.session.set({ statementStep: { ...step, error: '', ...values } });
    try {
        await save({ state: 'sending' });
        if (!/^(https?|blob):/i.test(url)) throw new Error(chrome.i18n.getMessage('errorDownloadNotRefetchable'));
        const server = await statementServer();
        const { buffer, filename } = await fetchPdf(url, options);
        const { hash, status } = await Statements.sendStatement(server, step, buffer, filename);
        await remember({ url, hash, filename });
        await logHistory({ url, filename, status, auto: false });
        await save({ state: 'sent', filename });
        notify('notifyStatementTitle', chrome.i18n.getMessage('statementSent', [step.name, filename]));
        return { status, filename };
    } catch (error) {
        await save({ state: 'error', error: error.message });
        notify('notifyErrorTitle', chrome.i18n.getMessage('statementFailed', [step.name, error.message]));
        throw error;
    } finally {
        stepBusy = false;
    }
}

// ---------------------------------------------------------------------------
// Automatic mode: watch for PDFs opened in a tab
// ---------------------------------------------------------------------------

// Results of the PDF check per URL, so reloads cost no requests. A "PDF" answer is kept for the
// service-worker lifetime; a "not a PDF" answer only for NEGATIVE_PROBE_MS, since a URL can start
// serving a PDF later.
const pdfProbeCache = new Map();
const PROBE_CACHE_MAX = 200;
const NEGATIVE_PROBE_MS = 2 * 60 * 1000;

/**
 * True when a URL serves a PDF. Needs host access. Order: ".pdf" path (no request); HEAD and its
 * Content-Type; if HEAD is refused (405/501 and the like) or the type is not telling
 * (octet-stream, missing), a GET for the first bytes only (Range) and a check for "%PDF-".
 * HTML, text and images are decided by HEAD alone.
 */
async function urlServesPdf(url) {
    if (Pdf.urlLooksLikePdf(url)) return true;
    const cached = pdfProbeCache.get(url);
    if (cached && (cached.pdf || Date.now() - cached.at < NEGATIVE_PROBE_MS)) return cached.pdf;
    const result = await probePdf(url);
    pdfProbeCache.delete(url);
    if (pdfProbeCache.size >= PROBE_CACHE_MAX) pdfProbeCache.delete(pdfProbeCache.keys().next().value);
    pdfProbeCache.set(url, { pdf: result, at: Date.now() });
    return result;
}

async function probePdf(url) {
    try {
        const head = await fetch(url, { method: 'HEAD', credentials: 'include' });
        const type = String(head.headers.get('content-type') || '').toLowerCase();
        if (head.ok && Pdf.isPdfContentType(type)) return true;
        if (head.ok && /^(text\/|image\/|video\/|audio\/|application\/(json|xhtml|javascript))/.test(type)) return false;
    } catch (e) {
        // Fall through to the GET probe: some servers drop HEAD entirely.
    }
    try {
        const controller = new AbortController();
        const response = await fetch(url, {
            credentials: 'include', headers: { Range: 'bytes=0-7' }, signal: controller.signal,
        });
        if (!response.ok) return false;
        if (Pdf.isPdfContentType(response.headers.get('content-type'))) {
            controller.abort();
            return true;
        }
        const reader = response.body && response.body.getReader();
        if (!reader) return false;
        const { value } = await reader.read();
        controller.abort();
        return Pdf.hasPdfMagic(value || new Uint8Array());
    } catch (e) {
        return false;
    }
}

// Tab URLs are only visible here for sites the user granted, i.e. the automatic-mode sites.
chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (changeInfo.status !== 'complete' || !tab || !tab.url) return;
    const url = tab.url;
    loadConfig().then(async (config) => {
        if (!Pdf.shouldAutoSend(url, config).send) return;
        if (!(await urlServesPdf(url))) return;
        chrome.storage.session.set({ [`pdfTab:${tabId}`]: url }).catch(() => {});
        await sendPdfAndNotify(url, { auto: true, title: tab.title });
    }).catch(() => {});
});

// Downloads are sent one after another, with one notification once no more
// arrive: a site may start dozens.
const BATCH_QUIET_MS = 4000;
let batchTimer;
let downloadQueue = Promise.resolve();
let downloadsWaiting = 0;
let batch = { sent: [], errors: [] };

function sendDownload(url, filename) {
    const options = { auto: true, download: true, quiet: true, filename };
    // The page may be closed before it is this file's turn.
    if (/^blob:/i.test(url)) {
        options.file = fetchPdf(url, options);
        options.file.catch(() => {}); // reported when it is this file's turn
    }
    downloadsWaiting += 1;
    downloadQueue = downloadQueue.then(async () => {
        // Chrome stops an idle worker after 30 seconds; any API call restarts that clock.
        const awake = setInterval(() => { chrome.storage.session.get('statementStep').catch(() => {}); }, 20_000);
        try {
            const result = await sendPdfAndNotify(url, options);
            if (result.status === 'sent') batch.sent.push(result.filename);
        } catch (error) {
            batch.errors.push(error.message);
        } finally {
            clearInterval(awake);
            downloadsWaiting -= 1;
            clearTimeout(batchTimer);
            if (!downloadsWaiting) batchTimer = setTimeout(notifyBatch, BATCH_QUIET_MS);
        }
    });
    return downloadQueue;
}

function notifyBatch() {
    const { sent, errors } = batch;
    batch = { sent: [], errors: [] };
    if (sent.length) {
        notify('notifyAutoSentTitle', sent.length === 1
            ? sent[0] : chrome.i18n.getMessage('notifyManySent', [String(sent.length)]));
    }
    if (errors.length) {
        notify('notifyErrorTitle', errors.length === 1
            ? errors[0] : chrome.i18n.getMessage('notifyManyFailed', [String(errors.length), errors[0]]));
    }
}

// PDFs a page builds itself (blob:) are kept by page-blobs.js, on the allowed sites only.
const PAGE_BLOBS_ID = 'page-blobs';
let pageBlobsQueue = Promise.resolve();

/** Register, change or remove page-blobs.js so that it matches the settings. */
function syncPageBlobs() {
    pageBlobsQueue = pageBlobsQueue.then(async () => {
        const { matches, excludeMatches } = Pdf.pageBlobSites(await loadConfig());
        const [current] = await chrome.scripting.getRegisteredContentScripts({ ids: [PAGE_BLOBS_ID] });
        if (current) await chrome.scripting.unregisterContentScripts({ ids: [PAGE_BLOBS_ID] });
        if (!matches.length) return;
        const files = ['scripts/page-blobs.js'];
        await chrome.scripting.registerContentScripts([{
            id: PAGE_BLOBS_ID, matches, excludeMatches, js: files, runAt: 'document_start', allFrames: true, world: 'MAIN',
        }]);
        // Tabs that are open already, so that nobody has to reload the page first.
        const blocked = excludeMatches.length ? await chrome.tabs.query({ url: excludeMatches }) : [];
        const skip = new Set(blocked.map((tab) => tab.id));
        const tabs = (await chrome.tabs.query({ url: matches })).filter((tab) => !skip.has(tab.id));
        await Promise.all(tabs.map((tab) => chrome.scripting.executeScript({
            target: { tabId: tab.id }, world: 'MAIN', files,
        }).catch(() => {})));
    }).catch(() => {});
    return pageBlobsQueue;
}

chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && CONFIG_KEYS.some((key) => key in changes)) syncPageBlobs();
});
chrome.runtime.onStartup.addListener(() => syncPageBlobs());

// Downloads: needs the optional "downloads" permission, which the user grants in the popup.
let watchingDownloads = false;

function watchDownloads() {
    if (watchingDownloads || !chrome.downloads || !chrome.downloads.onChanged) return;
    watchingDownloads = true;
    chrome.downloads.onChanged.addListener((delta) => {
        if (!delta.state || delta.state.current !== 'complete') return;
        chrome.downloads.search({ id: delta.id }).then(async ([item]) => {
            if (!item) return;
            const name = Pdf.baseName(item.filename);
            const step = await openStep();
            if (!stepBusy && Statements.downloadFitsStep(item, step, Date.now())) {
                await sendStepPdf(step, item.finalUrl || item.url, { download: true, filename: name });
                return;
            }
            const config = await loadConfig();
            const decision = Pdf.shouldAutoSendDownload(item, config);
            if (decision.reason === 'not-refetchable') {
                await logHistory({
                    url: item.referrer || '', filename: name, status: 'error', auto: true,
                    error: chrome.i18n.getMessage('errorDownloadNotRefetchable'),
                });
                return;
            }
            if (!decision.send) return;
            await sendDownload(item.finalUrl || item.url, name);
        }).catch(() => {});
    });
}

watchDownloads();
chrome.permissions.onAdded.addListener(() => {
    watchDownloads();
    syncPageBlobs();
});

chrome.tabs.onRemoved.addListener((tabId) => {
    chrome.storage.session.remove(`pdfTab:${tabId}`).catch(() => {});
});

/** Return the PDF URL shown in a tab, or '' if the tab does not show a PDF. */
async function pdfUrlForTab(tab) {
    if (!tab || !tab.url) return '';
    const key = `pdfTab:${tab.id}`;
    const stored = await chrome.storage.session.get(key);
    if (stored[key] && stored[key] === tab.url) return tab.url;
    if (!/^https?:/.test(tab.url)) return '';
    // Opening the popup grants activeTab, so a HEAD request to the tab's own URL is allowed.
    return (await urlServesPdf(tab.url)) ? tab.url : '';
}

// ---------------------------------------------------------------------------
// Context menu, keyboard shortcut and popup messages
// ---------------------------------------------------------------------------

chrome.runtime.onInstalled.addListener(() => {
    syncPageBlobs(); // Chrome forgets registered scripts when the extension is updated
    chrome.contextMenus.removeAll(() => {
        chrome.contextMenus.create({
            id: 'send-pdf',
            title: chrome.i18n.getMessage('menuSendPdf'),
            contexts: ['page', 'link'],
        });
        chrome.contextMenus.create({
            id: 'send-page',
            title: chrome.i18n.getMessage('menuSendPage'),
            contexts: ['page'],
        });
        chrome.contextMenus.create({
            id: 'send-url',
            title: chrome.i18n.getMessage('menuSendUrl'),
            contexts: ['page', 'link'],
        });
    });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
    const target = info.linkUrl || info.pageUrl;
    if (info.menuItemId === 'send-pdf') {
        // activeTab covers the page itself; a link to another site needs that site's permission.
        const sameOrigin = tab && tab.url && Pdf.originPattern(tab.url) === Pdf.originPattern(target);
        if (info.linkUrl && !sameOrigin) await requestOrigin(target);
        sendPdfAndNotify(target, { title: info.linkUrl ? '' : tab && tab.title }).catch(() => {});
    } else if (info.menuItemId === 'send-page') {
        sendPageAndNotify(tab).catch(() => {});
    } else if (info.menuItemId === 'send-url') {
        try {
            await sendUrlAndLog(target);
            notify('notifySentTitle', target);
        } catch (error) {
            notify('notifyErrorTitle', error.message);
        }
    }
});

chrome.commands.onCommand.addListener(async (command) => {
    if (command !== 'send-current-pdf') return;
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.url) return;
    sendPdfAndNotify(tab.url, { title: tab.title }).catch(() => {});
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    // Only accept messages from this extension's own pages (popup), never from web content.
    if (sender.id !== chrome.runtime.id || !String(sender.url || '').startsWith(chrome.runtime.getURL(''))) {
        return false;
    }

    const run = async () => {
        switch (message.type) {
            case 'GET_TAB_PDF':
                return { pdfUrl: await pdfUrlForTab(message.tab) };
            case 'SEND_PDF':
                return sendPdfAndNotify(message.url, { title: message.title });
            case 'SEND_PAGE':
                return sendPageAndNotify(message.tab);
            case 'LIST_STATEMENTS':
                return Statements.loadStatements(await statementServer(), message.month);
            case 'LIST_MISSING': {
                // Older tokens may send files but not read the list, and older servers do not have it.
                const wrong = { 403: 'missingNotAllowed', 404: 'missingNotThere' };
                const server = await statementServer();
                return Statements.loadMissing({
                    ...server,
                    error: async (response) => (wrong[response.status]
                        ? new Error(chrome.i18n.getMessage(wrong[response.status])) : server.error(response)),
                });
            }
            case 'SEND_STATEMENT': {
                const step = await openStep();
                if (!step) throw new Error(chrome.i18n.getMessage('statementNoStep'));
                return sendStepPdf(step, message.url, { title: message.title });
            }
            case 'SEND_URL':
                return sendUrlAndLog(message.url, message.filename);
            case 'TEST_CONNECTION': {
                const config = await loadConfig();
                const response = await serverFetch(apiUrl(config, '/api/mobile/whoami'), {
                    headers: authHeaders(config),
                    credentials: 'omit',
                });
                if (!response.ok) throw await errorFromResponse(response);
                return response.json().catch(() => ({}));
            }
            default:
                throw new Error('Unknown message');
        }
    };
    run()
        .then((data) => sendResponse({ success: true, data }))
        .catch((error) => sendResponse({ success: false, error: error.message }));
    return true;
});
