// "Fetch missing documents" in the popup: one account or letter at a time (#1631, #1951).
// The extension opens the page of the bank or sender and takes the PDF the user downloads there. It never reads,
// fills in or clicks anything on that page. Shares t, $, ask and runButton with popup.js.

const Statements = window.DocuElevateStatements;

let statementRows = [];
let statementStep = null;
let statementMonth = ''; // the month on screen, or Statements.OTHER for everything that is not a statement

const session = {
    get: async () => chrome.storage.session.get(['statementStep', 'statementMonth', 'statementSkipped']),
    set: (values) => chrome.storage.session.set(values),
};

/** The account to work on: the open step while it is unfinished, else the next missing one. */
function currentAccount(skipped) {
    const open = Statements.openAccounts(statementRows);
    const active = statementStep && statementStep.state !== 'sent'
        && open.find((row) => row.account_id === statementStep.accountId);
    return active || open.find((row) => !skipped.includes(row.account_id)) || open[0] || null;
}

/** "2026-11-30" as people here write it; a month or a year stays as it is. */
function dayText(period) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(period || '')) return period;
    return new Date(`${period}T12:00:00`).toLocaleDateString(chrome.i18n.getUILanguage());
}

function renderLast() {
    const el = $('statement-last');
    const step = statementStep;
    const texts = {
        sending: () => t('statementSending', [step.name]),
        sent: () => t('statementSent', [step.name, step.filename]),
        error: () => t('statementFailed', [step.name, step.error]),
    };
    const text = step && texts[step.state] ? texts[step.state]() : '';
    el.textContent = text;
    el.className = !text ? 'hidden' : { sending: 'info', sent: 'success', error: 'error' }[step.state];
}

async function renderStatements() {
    const { statementSkipped = [] } = await session.get();
    const row = currentAccount(statementSkipped);
    renderLast();
    $('statement-step').classList.toggle('hidden', !row);
    if (!row) return;
    const open = Statements.openAccounts(statementRows);
    const url = Statements.pageUrl(row.source.url);
    $('statement-count').textContent = t('statementCount', [String(open.length), String(statementRows.length)]);
    $('statement-name').textContent = Statements.accountName(row);
    $('statement-hint').textContent = [dayText(row.period), row.source.hint].filter(Boolean).join(' · ');
    $('statement-open').classList.toggle('hidden', !url);
    $('statement-no-page').classList.toggle('hidden', Boolean(url));
    const other = statementMonth === Statements.OTHER;
    $('statement-no-page').textContent = t(other ? 'missingNoPage' : 'statementNoPage');
    $('statement-tab').textContent = t(other ? 'missingTab' : 'statementTab');
    $('statement-skip').textContent = t(other ? 'missingSkip' : 'statementSkip');
    const waiting = Statements.stepWaits(statementStep, Date.now()) && statementStep.accountId === row.account_id
        && Boolean(statementStep.site);
    $('statement-waiting').classList.toggle('hidden', !waiting);
    const unwatched = statementStep && statementStep.state === 'open' && !statementStep.site
        && statementStep.accountId === row.account_id;
    $('statement-unwatched').classList.toggle('hidden', !unwatched);
    $('statement-tab').classList.toggle('hidden', !currentPdfUrl);
    $('statement-skip').classList.toggle('hidden', open.length < 2);
}

/** Show what is missing for *month*: its statements, or everything else with Statements.OTHER. */
async function loadStatements(month) {
    if (!month) return;
    const other = month === Statements.OTHER;
    const rows = await ask(other ? { type: 'LIST_MISSING' } : { type: 'LIST_STATEMENTS', month });
    statementRows = rows;
    statementMonth = month;
    await session.set({ statementMonth: month });
    $('statements-intro').classList.add('hidden');
    if (!other && !rows.length) setStatus(t('statementsNoAccounts'), 'info');
    else if (!Statements.openAccounts(rows).length) setStatus(t(other ? 'missingNone' : 'statementsNone'), 'success');
    else $('status').className = 'hidden';
    await renderStatements();
}

/** Remember which account is being worked on. *site* is empty when no download is to be watched. */
async function startStep(row, site) {
    statementStep = {
        month: statementMonth,
        accountId: row.account_id,
        name: Statements.accountName(row),
        site,
        openedAt: Date.now(),
        state: 'open',
    };
    await session.set({ statementStep });
}

async function shownAccount() {
    const { statementSkipped = [] } = await session.get();
    return currentAccount(statementSkipped);
}

let shown = null; // the account on screen, known before a click so that permissions.request comes first

$('statement-open').addEventListener('click', () => {
    const row = shown;
    if (!row) return;
    const url = Statements.pageUrl(row.source.url);
    const site = Statements.siteOf(url);
    // Remember the step first (Chrome may close the popup while its dialog is open), but ask for the
    // permission in the click itself, before any await.
    const started = startStep(row, site);
    const granted = chrome.permissions.request(Statements.stepAccess(site)).catch(() => false);
    runButton($('statement-open'), async () => {
        await started;
        if (!(await granted)) await startStep(row, '');
        // The new tab closes the popup; opening it again shows the same account and its instruction.
        await chrome.tabs.create({ url });
        await refresh();
    });
});

$('statement-tab').addEventListener('click', () => runButton($('statement-tab'), async () => {
    await startStep(shown, '');
    await ask({ type: 'SEND_STATEMENT', url: currentPdfUrl, title: currentTab && currentTab.title });
}));

// Some banks build the PDF inside the page or hand it out only once: it cannot be fetched again,
// so the user picks the saved file.
$('statement-file').addEventListener('change', () => runButton($('statement-file'), async () => {
    const file = $('statement-file').files[0];
    if (!file) return;
    await startStep(shown, '');
    const step = statementStep;
    const config = await loadConfig();
    if (!Pdf.isSafeServer(config.serverUrl)) throw new Error(t('errorInsecureServer'));
    const server = {
        url: config.serverUrl,
        token: config.apiToken,
        fetch: (url, init) => fetch(url, init),
        error: async (response) => new Error(!response ? t('errorNotPdf')
            : [401, 403].includes(response.status) ? t('errorAuth') : `HTTP ${response.status}`),
    };
    try {
        await session.set({ statementStep: { ...step, state: 'sending' } });
        await Statements.sendStatement(server, step, await file.arrayBuffer(), file.name);
        await session.set({ statementStep: { ...step, state: 'sent', filename: file.name } });
    } catch (error) {
        await session.set({ statementStep: { ...step, state: 'error', error: error.message } });
    } finally {
        $('statement-file').value = '';
    }
}));

$('statement-skip').addEventListener('click', async () => {
    const { statementSkipped = [] } = await session.get();
    const open = Statements.openAccounts(statementRows);
    const skipped = [...new Set([...statementSkipped, shown.account_id])];
    // Once every account was skipped, start over.
    const rest = open.some((row) => !skipped.includes(row.account_id));
    statementStep = null;
    await chrome.storage.session.remove('statementStep');
    await session.set({ statementSkipped: rest ? skipped : [] });
    await refresh();
});

async function refresh() {
    await renderStatements();
    shown = await shownAccount();
}

async function startList(month) {
    await chrome.storage.session.remove('statementSkipped');
    await loadStatements(month);
    shown = await shownAccount();
}

$('statements-load').addEventListener('click', () => runButton($('statements-load'),
    () => startList($('statements-month').value)));

$('missing-load').addEventListener('click', () => runButton($('missing-load'), () => startList(Statements.OTHER)));

document.addEventListener('popup-ready', async () => {
    const stored = await session.get();
    statementStep = stored.statementStep || null;
    const month = stored.statementMonth;
    $('statements-month').value = month && month !== Statements.OTHER ? month : Statements.previousMonth(new Date());
    // Only when a round is under way: opening the popup alone asks the server nothing.
    if (month) await runButton($(month === Statements.OTHER ? 'missing-load' : 'statements-load'), () => loadStatements(month));
    shown = await shownAccount();
});

chrome.storage.onChanged.addListener(async (changes, area) => {
    if (area !== 'session' || !changes.statementStep) return;
    statementStep = changes.statementStep.newValue || null;
    renderLast();
    if (statementStep && statementStep.state === 'sent') {
        await loadStatements(statementMonth).catch((error) => setStatus(error.message, 'error'));
        shown = await shownAccount();
    }
});
