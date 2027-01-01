// "Fetch statements": the pure helpers and the calls to the DocuElevate server (#1631).
// Loaded by the service worker, by the popup and by the Node tests. Needs pdf-core.js.
//
// A "step" is the one account the user is working on. It lives in chrome.storage.session:
// { month, accountId, name, site, openedAt, state: 'open' | 'sending' | 'sent' | 'error', filename, error }
// For another missing document (#1951) *month* is OTHER and *accountId* is the key of the entry on the server.

(function (root) {
    'use strict';

    const Pdf = typeof module !== 'undefined' && module.exports ? require('./pdf-core.js') : root.DocuElevatePdf;

    /** Stands for a month when the other missing documents are fetched: bills, yearly letters, receipts. */
    const OTHER = 'other';
    /** A step stops watching downloads after this time, so a forgotten one never catches a later PDF. */
    const STEP_MS = 30 * 60 * 1000;
    // Endings under which every customer has their own name one level further down ("bank.co.uk").
    const SECOND_LEVEL = ['ac', 'co', 'com', 'gov', 'net', 'or', 'org'];

    /** The month before *now* as "2026-11": the one whose statements are due. */
    function previousMonth(now) {
        const first = new Date(now.getFullYear(), now.getMonth() - 1, 1);
        return `${first.getFullYear()}-${String(first.getMonth() + 1).padStart(2, '0')}`;
    }

    /** The web address of a bank page if it is a plain https link, else ''. */
    function pageUrl(value) {
        try {
            const url = new URL(String(value || ''));
            return url.protocol === 'https:' && !url.username && !url.password ? url.href : '';
        } catch (e) {
            return '';
        }
    }

    /**
     * The bank's own domain: "https://www.bank.example/x" -> "bank.example". Banks often serve the
     * postbox from another subdomain than the page the link points to.
     */
    function siteOf(value) {
        const url = pageUrl(value);
        if (!url) return '';
        const host = new URL(url).hostname.toLowerCase();
        if (/^[\d.]+$/.test(host) || host.includes(':')) return host;
        const labels = host.split('.');
        const deep = labels.length > 2 && SECOND_LEVEL.includes(labels[labels.length - 2])
            && labels[labels.length - 1].length === 2;
        return labels.slice(deep ? -3 : -2).join('.');
    }

    /** What Chrome is asked for when the user opens a bank page: that one bank, and noticing downloads. */
    function stepAccess(site) {
        const access = { permissions: ['downloads'] };
        // "*.bank.example" covers the domain itself and its subdomains, in one line of Chrome's dialog.
        if (site) access.origins = [`https://${/^[\d.]+$/.test(site) ? '' : '*.'}${site}/*`];
        return access;
    }

    /** Name of an account as the checklist shows it. */
    function accountName(row) {
        return [row.institution, row.label].filter(Boolean).join(' ') + (row.last4 ? ` …${row.last4}` : '');
    }

    /** The accounts whose statement is still to be fetched. "uploaded" ones are on their way. */
    function openAccounts(rows) {
        return (rows || []).filter((row) => row.state === 'missing');
    }

    /** True while *step* waits for a file. After an error the user may simply download again. */
    function stepWaits(step, now) {
        return Boolean(step) && (step.state === 'open' || step.state === 'error') && now - step.openedAt < STEP_MS;
    }

    /**
     * Does a finished download belong to the open step? It must be a PDF that was started after the
     * bank page was opened, and come from that bank (its own address or the page it was clicked on).
     */
    function downloadFitsStep(item, step, now) {
        if (!stepWaits(step, now) || !step.site || !Pdf.downloadIsPdf(item)) return false;
        if (item.startTime && Date.parse(item.startTime) < step.openedAt) return false;
        return [item.finalUrl, item.url, item.referrer].some((value) => {
            try {
                const host = new URL(String(value || '').replace(/^blob:/, '')).hostname;
                return Pdf.hostMatchesDomains(host, [step.site]);
            } catch (e) {
                return false;
            }
        });
    }

    async function call(server, path, init) {
        const response = await server.fetch(server.url.replace(/\/+$/, '') + path, {
            ...init,
            headers: { ...(init && init.headers), Authorization: `Bearer ${server.token}` },
            credentials: 'omit',
        });
        if (!response.ok) throw await server.error(response);
        return response.json().catch(() => ({}));
    }

    /** The checklist of one month. *server* is { url, token, fetch, error(response) }. */
    async function loadStatements(server, month) {
        const data = await call(server, `/api/receipt-months/${month}/statements`);
        return Array.isArray(data.statements) ? data.statements : [];
    }

    /**
     * Everything else that is missing, in the shape of the checklist. Statements have their own list with a
     * month. What can be fetched from a stored page comes first.
     */
    function missingRows(entries) {
        const rows = (entries || []).filter((one) => one.source !== 'statement').map((one) => ({
            account_id: one.key,
            institution: one.title,
            label: one.sender === one.title ? '' : one.sender,
            period: one.period,
            state: one.uploaded ? 'uploaded' : 'missing',
            source: { url: one.url, hint: one.hint },
        }));
        const without = (row) => Number(!pageUrl(row.source.url));
        return rows.sort((a, b) => without(a) - without(b));
    }

    async function loadMissing(server) {
        return missingRows((await call(server, '/api/missing')).entries);
    }

    /**
     * Upload one file and tell the server which account and month, or which missing document, it is for.
     * A file DocuElevate has already is not stored again, only linked.
     */
    async function sendStatement(server, step, buffer, filename) {
        if (!Pdf.hasPdfMagic(new Uint8Array(buffer))) throw await server.error(null);
        const hash = await Pdf.sha256Hex(buffer);
        const form = new FormData();
        form.append('file', new Blob([buffer], { type: 'application/pdf' }), filename);
        const uploaded = await call(server, '/api/ui-upload', { method: 'POST', body: form });
        const other = step.month === OTHER;
        const path = other ? '/api/missing/file' : `/api/receipt-months/${step.month}/accounts/${step.accountId}`;
        await call(server, path, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(other ? { key: step.accountId, upload_hash: hash } : { upload_hash: hash }),
        });
        return { hash, status: uploaded.status === 'duplicate' ? 'duplicate' : 'sent' };
    }

    const api = {
        OTHER,
        STEP_MS,
        previousMonth,
        pageUrl,
        siteOf,
        stepAccess,
        accountName,
        openAccounts,
        stepWaits,
        downloadFitsStep,
        loadStatements,
        missingRows,
        loadMissing,
        sendStatement,
    };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    } else {
        root.DocuElevateStatements = api;
    }
})(typeof self !== 'undefined' ? self : this);
