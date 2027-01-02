// Popup for the DocuElevate browser extension.
// All text is set with textContent; nothing from pages or the server goes into innerHTML.

const Pdf = window.DocuElevatePdf;
const t = (key, subs) => chrome.i18n.getMessage(key, subs) || key;
const $ = (id) => document.getElementById(id);

let currentTab = null;
let currentPdfUrl = '';

document.addEventListener('DOMContentLoaded', async () => {
    document.documentElement.lang = chrome.i18n.getUILanguage();
    document.querySelectorAll('[data-i18n]').forEach((el) => {
        el.textContent = t(el.dataset.i18n);
    });
    $('auto-domains').placeholder = t('autoDomainsPlaceholder');
    $('auto-excluded').placeholder = t('autoDomainsPlaceholder');

    const config = await loadConfig();
    $('server-url').value = config.serverUrl || '';
    $('api-token').value = config.apiToken || '';
    $('auto-send').checked = Boolean(config.autoSend);
    $('auto-downloads').checked = Boolean(config.autoDownloads);
    $(config.autoAllDomains ? 'auto-all' : 'auto-listed').checked = true;
    $('auto-domains').value = (config.autoDomains || []).join('\n');
    $('auto-excluded').value = (config.autoExcludedDomains || []).join('\n');
    updateAutoOptions();

    [currentTab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const reply = await chrome.runtime.sendMessage({ type: 'GET_TAB_PDF', tab: currentTab });
    currentPdfUrl = (reply && reply.success && reply.data.pdfUrl) || '';
    renderPdfCard();

    const serverOk = config.serverUrl
        && await chrome.permissions.contains({ origins: [Pdf.originPattern(config.serverUrl)] });
    const insecure = Boolean(config.serverUrl) && !Pdf.isSafeServer(config.serverUrl);
    if (config.serverUrl && config.apiToken && serverOk && !insecure) {
        show('main');
    } else {
        show('setup');
        if (config.serverUrl && config.apiToken) setStatus(t(insecure ? 'errorInsecureServer' : 'errorServerAccess'), 'error');
    }
    await updateAccessHint();
    await renderHistory();
    document.dispatchEvent(new Event('popup-ready'));
});

function show(view) {
    $('setup-section').classList.toggle('hidden', view !== 'setup');
    $('main-section').classList.toggle('hidden', view !== 'main');
    $('toggle-settings').textContent = view === 'setup' ? t('back') : t('settings');
}

function renderPdfCard() {
    const hasPdf = Boolean(currentPdfUrl);
    $('pdf-name').textContent = hasPdf ? Pdf.pdfFilename(currentPdfUrl, null, currentTab && currentTab.title) : '';
    $('pdf-name').classList.toggle('hidden', !hasPdf);
    $('no-pdf').classList.toggle('hidden', hasPdf);
    $('send-pdf').disabled = !hasPdf;
    const canSendUrl = Boolean(currentTab && /^https?:/.test(currentTab.url || ''));
    $('send-url').classList.toggle('hidden', hasPdf || !canSendUrl);
    $('send-page').classList.toggle('hidden', hasPdf || !canSendUrl);
}

function setStatus(message, type) {
    const el = $('status');
    el.textContent = message;
    el.className = type || 'info';
}

async function loadConfig() {
    const local = await chrome.storage.local.get([
        'serverUrl', 'apiToken', 'autoSend', 'autoAllDomains', 'autoDomains', 'autoExcludedDomains', 'autoDownloads',
    ]);
    if (!local.serverUrl) {
        const synced = await chrome.storage.sync.get(['serverUrl']);
        if (synced.serverUrl) local.serverUrl = synced.serverUrl;
    }
    return local;
}

async function runButton(button, work) {
    button.disabled = true;
    button.classList.add('loading');
    try {
        await work();
    } catch (error) {
        setStatus(error.message, 'error');
    } finally {
        button.disabled = false;
        button.classList.remove('loading');
    }
}

async function ask(message) {
    const reply = await chrome.runtime.sendMessage(message);
    if (!reply || !reply.success) throw new Error((reply && reply.error) || 'Error');
    return reply.data;
}

// --- Settings ---------------------------------------------------------------

$('toggle-settings').addEventListener('click', () => {
    show($('setup-section').classList.contains('hidden') ? 'setup' : 'main');
});

$('open-token-page').addEventListener('click', () => {
    const base = $('server-url').value.trim().replace(/\/+$/, '');
    if (/^https?:\/\//.test(base)) chrome.tabs.create({ url: `${base}/api-tokens` });
    else setStatus(t('errorBadUrl'), 'error');
});

$('save-config').addEventListener('click', () => {
    const serverUrl = $('server-url').value.trim().replace(/\/+$/, '');
    const pattern = Pdf.originPattern(serverUrl);
    if (!pattern) {
        setStatus(t('errorBadUrl'), 'error');
        return;
    }
    if (!Pdf.isSafeServer(serverUrl)) {
        setStatus(t('errorInsecureServer'), 'error');
        return;
    }
    // Store the settings first: on some systems Chrome closes the popup while its permission
    // dialog is open, and the user would otherwise have to type everything again.
    const stored = chrome.storage.local.set({ serverUrl, apiToken: $('api-token').value.trim() });
    // permissions.request must be called directly in the click, before any await.
    const granted = chrome.permissions.request({ origins: [pattern] });
    runButton($('save-config'), async () => {
        await stored;
        if (!(await granted)) {
            setStatus(t('errorServerAccess'), 'error');
            return;
        }
        await testServer();
    });
});

async function testServer() {
    setStatus(t('testing'), 'info');
    const me = await ask({ type: 'TEST_CONNECTION' });
    setStatus(t('connectedAs', [me.display_name || me.email || me.owner_id || '?']), 'success');
    show('main');
}

// --- Sending ----------------------------------------------------------------

$('send-pdf').addEventListener('click', () => runButton($('send-pdf'), async () => {
    setStatus(t('sending'), 'info');
    const result = await ask({ type: 'SEND_PDF', url: currentPdfUrl, title: currentTab && currentTab.title });
    const key = result.status === 'duplicate' ? 'duplicateOk' : 'sentOk';
    setStatus(t(key, [result.filename]), 'success');
}));

$('send-page').addEventListener('click', () => runButton($('send-page'), async () => {
    setStatus(t('sendingPage'), 'info');
    const result = await ask({ type: 'SEND_PAGE', tab: currentTab });
    setStatus(t(result.status === 'duplicate' ? 'duplicateOk' : 'pageSentOk', [result.filename]), 'success');
}));

$('send-url').addEventListener('click', () => runButton($('send-url'), async () => {
    setStatus(t('sending'), 'info');
    await ask({ type: 'SEND_URL', url: currentTab.url });
    setStatus(t('urlSentOk'), 'success');
}));

// --- Automatic mode -----------------------------------------------------------

function updateAutoOptions() {
    const on = $('auto-send').checked;
    $('auto-options').classList.toggle('hidden', !on);
    const listed = $('auto-listed').checked;
    $('auto-domains').disabled = !listed;
    $('add-site').disabled = !listed;
    $('save-list').disabled = !listed;
}

function currentAutoConfig() {
    return {
        autoSend: $('auto-send').checked,
        autoAllDomains: $('auto-all').checked,
        autoDomains: Pdf.parseDomainList($('auto-domains').value),
        autoExcludedDomains: Pdf.parseDomainList($('auto-excluded').value),
        autoDownloads: $('auto-downloads').checked,
    };
}

/** Everything automatic mode needs: site access, plus "downloads" when downloaded PDFs are sent too. */
function autoAccess(cfg) {
    const access = { origins: Pdf.autoPatterns(cfg) };
    if (cfg.autoDownloads) access.permissions = ['downloads'];
    return access;
}

/** Show the "allow access" button when automatic mode lacks host access for its sites. */
async function updateAccessHint() {
    const cfg = currentAutoConfig();
    const access = autoAccess(cfg);
    const needed = access.origins.length > 0 || Boolean(access.permissions);
    const missing = cfg.autoSend && needed && !(await chrome.permissions.contains(access));
    $('auto-access').classList.toggle('hidden', !missing);
}

/**
 * Save the automatic-mode settings. When called from a click, ask Chrome for access to the
 * chosen sites first: permissions.request must run before any await.
 */
function saveAuto(fromClick) {
    const cfg = currentAutoConfig();
    $('auto-domains').value = cfg.autoDomains.join('\n');
    $('auto-excluded').value = cfg.autoExcludedDomains.join('\n');
    const access = autoAccess(cfg);
    const needed = access.origins.length > 0 || Boolean(access.permissions);
    // Save before asking for access: Chrome may close the popup while its dialog is open.
    const stored = chrome.storage.local.set(cfg);
    const request = fromClick && cfg.autoSend && needed
        ? chrome.permissions.request(access).catch(() => false)
        : Promise.resolve(true);
    return Promise.all([stored, request]).then(async () => {
        updateAutoOptions();
        await updateAccessHint();
        setStatus(t('saved'), 'success');
    });
}

['auto-send', 'auto-downloads', 'auto-listed', 'auto-all'].forEach((id) => $(id).addEventListener('click', () => saveAuto(true)));
$('auto-domains').addEventListener('change', () => saveAuto(false));
$('auto-excluded').addEventListener('change', () => saveAuto(false));
$('save-excluded').addEventListener('click', () => saveAuto(false));
$('save-list').addEventListener('click', () => saveAuto(true));
$('grant-auto').addEventListener('click', () => saveAuto(true));

function currentTabDomain() {
    try {
        return Pdf.normalizeDomain(new URL(currentTab.url).hostname.replace(/^www\./, ''));
    } catch (e) {
        return '';
    }
}

function addToList(textareaId, domain) {
    const domains = Pdf.parseDomainList($(textareaId).value);
    if (!domains.includes(domain)) domains.push(domain);
    $(textareaId).value = domains.join('\n');
}

$('add-site').addEventListener('click', () => {
    const domain = currentTabDomain();
    if (!domain) return;
    addToList('auto-domains', domain);
    saveAuto(true);
});

$('exclude-site').addEventListener('click', () => {
    const domain = currentTabDomain();
    if (!domain) return;
    addToList('auto-excluded', domain);
    saveAuto(false);
});

// --- History ----------------------------------------------------------------

const HISTORY_STATUS = {
    sent: 'historySent', page: 'historyPage', duplicate: 'historyDuplicate', url: 'historyUrl', error: 'historyError',
};

/** Show the local upload history (newest first). Uses textContent only. */
async function renderHistory() {
    const { history = [] } = await chrome.storage.local.get('history');
    const list = $('history-list');
    list.replaceChildren();
    $('history-empty').classList.toggle('hidden', history.length > 0);
    $('clear-history').classList.toggle('hidden', history.length === 0);
    const timeFormat = new Intl.DateTimeFormat(chrome.i18n.getUILanguage(), {
        day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
    });
    history.forEach((entry) => {
        const item = document.createElement('li');
        item.className = `history-item ${entry.status}`;
        const name = document.createElement('div');
        name.className = 'history-name';
        name.textContent = entry.filename || Pdf.pdfFilename(entry.url || '', null, '') || entry.url || '?';
        const meta = document.createElement('div');
        meta.className = 'history-meta';
        const parts = [timeFormat.format(new Date(entry.at)), t(HISTORY_STATUS[entry.status] || 'historyError')];
        if (entry.auto) parts.push(t('historyAuto'));
        meta.textContent = parts.join(' · ');
        item.append(name, meta);
        if (entry.error) {
            const err = document.createElement('div');
            err.className = 'history-error';
            err.textContent = entry.error;
            item.append(err);
        }
        if (/^https?:\/\//.test(entry.url || '')) {
            const link = document.createElement('a');
            link.className = 'history-url';
            link.href = entry.url;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            link.textContent = entry.url;
            link.title = entry.url;
            item.append(link);
        }
        list.append(item);
    });
}

$('clear-history').addEventListener('click', async () => {
    await chrome.storage.local.remove('history');
    await renderHistory();
});

chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.history) renderHistory();
});
