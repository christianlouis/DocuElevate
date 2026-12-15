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

    const config = await loadConfig();
    $('server-url').value = config.serverUrl || '';
    $('api-token').value = config.apiToken || '';
    $('auto-send').checked = Boolean(config.autoSend);
    $(config.autoAllDomains ? 'auto-all' : 'auto-listed').checked = true;
    $('auto-domains').value = (config.autoDomains || []).join('\n');
    updateAutoOptions();

    [currentTab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const reply = await chrome.runtime.sendMessage({ type: 'GET_TAB_PDF', tab: currentTab });
    currentPdfUrl = (reply && reply.success && reply.data.pdfUrl) || '';
    renderPdfCard();

    if (config.serverUrl && config.apiToken) {
        show('main');
    } else {
        show('setup');
    }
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
}

function setStatus(message, type) {
    const el = $('status');
    el.textContent = message;
    el.className = type || 'info';
}

async function loadConfig() {
    const local = await chrome.storage.local.get(['serverUrl', 'apiToken', 'autoSend', 'autoAllDomains', 'autoDomains']);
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

$('save-config').addEventListener('click', () => runButton($('save-config'), async () => {
    const serverUrl = $('server-url').value.trim().replace(/\/+$/, '');
    let parsed;
    try {
        parsed = new URL(serverUrl);
    } catch (e) {
        parsed = null;
    }
    if (!parsed || !/^https?:$/.test(parsed.protocol)) {
        setStatus(t('errorBadUrl'), 'error');
        return;
    }
    await chrome.storage.local.set({ serverUrl, apiToken: $('api-token').value.trim() });
    setStatus(t('testing'), 'info');
    const me = await ask({ type: 'TEST_CONNECTION' });
    setStatus(t('connectedAs', [me.display_name || me.email || me.owner_id || '?']), 'success');
    show('main');
}));

// --- Sending ----------------------------------------------------------------

$('send-pdf').addEventListener('click', () => runButton($('send-pdf'), async () => {
    setStatus(t('sending'), 'info');
    const result = await ask({ type: 'SEND_PDF', url: currentPdfUrl, title: currentTab && currentTab.title });
    const key = result.status === 'duplicate' ? 'duplicateOk' : 'sentOk';
    setStatus(t(key, [result.filename]), 'success');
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
}

async function saveAuto() {
    const domains = Pdf.parseDomainList($('auto-domains').value);
    await chrome.storage.local.set({
        autoSend: $('auto-send').checked,
        autoAllDomains: $('auto-all').checked,
        autoDomains: domains,
    });
    updateAutoOptions();
    setStatus(t('saved'), 'success');
}

['auto-send', 'auto-listed', 'auto-all'].forEach((id) => $(id).addEventListener('change', saveAuto));
$('auto-domains').addEventListener('change', async () => {
    $('auto-domains').value = Pdf.parseDomainList($('auto-domains').value).join('\n');
    await saveAuto();
});

$('add-site').addEventListener('click', async () => {
    let host = '';
    try {
        host = new URL(currentTab.url).hostname;
    } catch (e) {
        host = '';
    }
    const domain = Pdf.normalizeDomain(host.replace(/^www\./, ''));
    if (!domain) return;
    const domains = Pdf.parseDomainList($('auto-domains').value);
    if (!domains.includes(domain)) domains.push(domain);
    $('auto-domains').value = domains.join('\n');
    await saveAuto();
});
