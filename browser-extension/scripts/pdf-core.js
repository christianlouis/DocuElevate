// Pure helpers for sending PDFs to DocuElevate.
// Loaded by the service worker via importScripts() and by Node tests via require().

(function (root) {
    'use strict';

    const MAX_REMEMBERED = 500;
    const MAX_HISTORY = 50;

    /** True when a Content-Type header value names a PDF. */
    function isPdfContentType(value) {
        if (!value) return false;
        const type = String(value).split(';')[0].trim().toLowerCase();
        return type === 'application/pdf' || type === 'application/x-pdf';
    }

    /** True when the first bytes of a buffer are the PDF magic "%PDF-". */
    function hasPdfMagic(bytes) {
        if (!bytes || bytes.length < 5) return false;
        // PDF readers accept the header within the first 1024 bytes.
        const limit = Math.min(bytes.length - 4, 1024);
        for (let i = 0; i < limit; i++) {
            if (bytes[i] === 0x25 && bytes[i + 1] === 0x50 && bytes[i + 2] === 0x44 &&
                bytes[i + 3] === 0x46 && bytes[i + 4] === 0x2d) {
                return true;
            }
        }
        return false;
    }

    /** True when a URL path looks like a PDF file. */
    function urlLooksLikePdf(url) {
        try {
            return new URL(url).pathname.toLowerCase().endsWith('.pdf');
        } catch (e) {
            return false;
        }
    }

    /** Normalise a user-typed domain ("https://Bank.de/x" -> "bank.de"). Returns '' if invalid. */
    function normalizeDomain(value) {
        let v = String(value || '').trim().toLowerCase();
        if (!v) return '';
        v = v.replace(/^[a-z]+:\/\//, '').split('/')[0].split(':')[0];
        v = v.replace(/^\*\./, '').replace(/^\.+|\.+$/g, '');
        return /^[a-z0-9.-]+$/.test(v) ? v : '';
    }

    /** Parse a textarea (one domain per line, commas allowed) into a unique list. */
    function parseDomainList(text) {
        const out = [];
        String(text || '').split(/[\s,]+/).forEach((part) => {
            const d = normalizeDomain(part);
            if (d && !out.includes(d)) out.push(d);
        });
        return out;
    }

    /** True when host equals a listed domain or is a subdomain of one. */
    function hostMatchesDomains(host, domains) {
        const h = String(host || '').toLowerCase();
        if (!h) return false;
        return (domains || []).some((d) => h === d || h.endsWith('.' + d));
    }

    /**
     * Decide whether an observed PDF navigation should be uploaded automatically.
     * Returns { send: boolean, reason: string }.
     */
    function shouldAutoSend(url, config) {
        const cfg = config || {};
        if (!cfg.autoSend) return { send: false, reason: 'auto-off' };
        if (!cfg.serverUrl || !cfg.apiToken) return { send: false, reason: 'not-configured' };
        let target;
        try {
            target = new URL(url);
        } catch (e) {
            return { send: false, reason: 'bad-url' };
        }
        if (target.protocol !== 'https:' && target.protocol !== 'http:') {
            return { send: false, reason: 'scheme' };
        }
        // Never re-upload PDFs that are opened from DocuElevate itself.
        // Same host on any port, and any subdomain of it, counts as the server (no feedback loop).
        try {
            const server = new URL(cfg.serverUrl).hostname.toLowerCase();
            const host = target.hostname.toLowerCase();
            if (host === server || host.endsWith('.' + server)) return { send: false, reason: 'own-server' };
        } catch (e) {
            return { send: false, reason: 'not-configured' };
        }
        if (hostMatchesDomains(target.hostname, cfg.autoExcludedDomains)) return { send: false, reason: 'excluded' };
        if (cfg.autoAllDomains) return { send: true, reason: 'all-domains' };
        if (hostMatchesDomains(target.hostname, cfg.autoDomains)) return { send: true, reason: 'domain' };
        return { send: false, reason: 'domain-not-listed' };
    }

    /** Base name of a downloaded file's local path (Windows or POSIX separators). */
    function baseName(path) {
        return String(path || '').split(/[\\/]/).pop() || '';
    }

    /** True when a chrome.downloads item looks like a PDF (MIME type, file name or URL). */
    function downloadIsPdf(item) {
        if (!item) return false;
        if (isPdfContentType(item.mime)) return true;
        if (baseName(item.filename).toLowerCase().endsWith('.pdf')) return true;
        return urlLooksLikePdf(item.finalUrl || item.url);
    }

    /** The site a blob: URL belongs to: "blob:https://bank.example/uuid" -> "https://bank.example". Else ''. */
    function blobOrigin(url) {
        const match = /^blob:(https?:\/\/[^/]+)\//i.exec(String(url || ''));
        return match ? match[1] : '';
    }

    /**
     * Decide whether a finished download should be sent automatically. The download URL and the
     * page it came from (referrer) are both checked: either one on the own server or the exclusion
     * list blocks it; either one allowed by the site rules sends it. A file the page built itself
     * (blob:) counts as coming from that page's site.
     */
    function shouldAutoSendDownload(item, config) {
        const cfg = config || {};
        if (!cfg.autoDownloads) return { send: false, reason: 'downloads-off' };
        if (!downloadIsPdf(item)) return { send: false, reason: 'not-pdf' };
        const url = item.finalUrl || item.url || '';
        const candidates = [blobOrigin(url) || url, item.referrer].filter(Boolean);
        const decisions = candidates.map((u) => shouldAutoSend(u, cfg));
        const blocking = decisions.find((d) => d.reason === 'own-server' || d.reason === 'excluded');
        if (blocking) return { send: false, reason: blocking.reason };
        if (!decisions.some((d) => d.send)) return { send: false, reason: decisions[0] ? decisions[0].reason : 'bad-url' };
        if (!/^(https?|blob|data):/i.test(url)) return { send: false, reason: 'not-refetchable' };
        return { send: true, reason: 'download' };
    }

    /** Best-effort filename for a PDF from Content-Disposition, URL or tab title. */
    function pdfFilename(url, contentDisposition, title) {
        let name = '';
        if (contentDisposition) {
            const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(contentDisposition);
            const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(contentDisposition);
            try {
                if (star) name = decodeURIComponent(star[1].trim().replace(/^"|"$/g, ''));
            } catch (e) {
                name = '';
            }
            if (!name && plain) name = plain[1].trim();
        }
        if (!name) {
            try {
                const last = new URL(url).pathname.split('/').filter(Boolean).pop() || '';
                name = decodeURIComponent(last);
            } catch (e) {
                name = '';
            }
        }
        if (!name && title) name = String(title);
        name = name.replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '_').trim().slice(0, 150);
        if (!name) name = 'document';
        if (!name.toLowerCase().endsWith('.pdf')) name += '.pdf';
        return name;
    }

    /** Hex SHA-256 of an ArrayBuffer / Uint8Array using Web Crypto. */
    async function sha256Hex(data, cryptoImpl) {
        const c = cryptoImpl || (typeof crypto !== 'undefined' ? crypto : null);
        const digest = await c.subtle.digest('SHA-256', data);
        return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('');
    }

    /** Look up a URL or hash in the remembered-sends list. */
    function findSent(list, { url, hash }) {
        return (list || []).find((e) => (hash && e.hash === hash) || (url && e.url === url)) || null;
    }

    /** Return a new list with the entry added at the front, capped in size. */
    function rememberSent(list, entry) {
        const rest = (list || []).filter((e) => e.hash !== entry.hash);
        return [entry].concat(rest).slice(0, MAX_REMEMBERED);
    }

    /** Newest-first upload history for the popup, capped at MAX_HISTORY entries. */
    function addHistory(list, entry) {
        return [entry].concat(list || []).slice(0, MAX_HISTORY);
    }

    /** Chrome match pattern that covers one URL's host, e.g. "https://bank.example/*". '' if invalid. */
    function originPattern(url) {
        try {
            const u = new URL(url);
            if (u.protocol !== 'https:' && u.protocol !== 'http:') return '';
            return `${u.protocol}//${u.hostname}/*`;
        } catch (e) {
            return '';
        }
    }

    /**
     * May documents and the token be sent to this address? https always; plain http only inside the
     * user's own network (this computer, private addresses, names without a public domain).
     */
    function isSafeServer(url) {
        let u;
        try {
            u = new URL(url);
        } catch (e) {
            return false;
        }
        if (u.protocol === 'https:') return true;
        if (u.protocol !== 'http:') return false;
        const host = u.hostname.toLowerCase();
        if (host.startsWith('[')) return host === '[::1]' || /^\[(f[cd]|fe[89ab])[0-9a-f]{0,2}:/.test(host);
        const ip = host.match(/^(\d+)\.(\d+)\.\d+\.\d+$/);
        if (ip) {
            const [a, b] = [Number(ip[1]), Number(ip[2])];
            return a === 127 || a === 10 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31)
                || (a === 169 && b === 254) || (a === 100 && b >= 64 && b <= 127);
        }
        return !host.includes('.') || /\.(localhost|local|lan|home|internal|home\.arpa|fritz\.box)$/.test(host);
    }

    /** Match patterns for the automatic mode: listed domains and their subdomains, or every site. */
    function autoPatterns(config) {
        const cfg = config || {};
        if (cfg.autoAllDomains) return ['https://*/*', 'http://*/*'];
        const out = [];
        (cfg.autoDomains || []).forEach((d) => {
            out.push(`*://${d}/*`, `*://*.${d}/*`);
        });
        return out;
    }

    /** Sites on which PDFs built by the page are kept for a download: { matches, excludeMatches }. */
    function pageBlobSites(config) {
        const cfg = config || {};
        if (!cfg.autoSend || !cfg.autoDownloads || !cfg.serverUrl || !cfg.apiToken) {
            return { matches: [], excludeMatches: [] };
        }
        const excluded = autoPatterns({ autoDomains: cfg.autoExcludedDomains });
        return {
            matches: autoPatterns(cfg),
            excludeMatches: [originPattern(cfg.serverUrl), ...excluded].filter(Boolean),
        };
    }

    const api = {
        MAX_REMEMBERED,
        isPdfContentType,
        hasPdfMagic,
        urlLooksLikePdf,
        normalizeDomain,
        parseDomainList,
        hostMatchesDomains,
        shouldAutoSend,
        pdfFilename,
        sha256Hex,
        findSent,
        rememberSent,
        addHistory,
        MAX_HISTORY,
        originPattern,
        isSafeServer,
        autoPatterns,
        baseName,
        downloadIsPdf,
        shouldAutoSendDownload,
        blobOrigin,
        pageBlobSites,
    };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    } else {
        root.DocuElevatePdf = api;
    }
})(typeof self !== 'undefined' ? self : this);
