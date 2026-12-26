// Runs inside pages the user allowed for automatic sending, and only while "Also send PDFs I
// download" is on (registered by background.js). Some sites build a PDF in the page and offer it
// as a blob: download. That address is often withdrawn at once, so the file cannot be loaded
// again. This keeps such PDFs for a few minutes so that the extension can pick up the one the
// user downloaded. Nothing is sent from here, and nothing else on the page is read or changed.

(function () {
    'use strict';

    const KEY = Symbol.for('docuelevate.pdfBlobs');
    const KEEP_MS = 5 * 60 * 1000;
    const MAX_TOTAL_BYTES = 100 * 1024 * 1024;
    if (window[KEY]) return;

    const kept = new Map(); // blob: URL -> Blob, oldest first
    let total = 0;
    Object.defineProperty(window, KEY, { value: kept });

    const drop = (url) => {
        const blob = kept.get(url);
        if (!blob) return;
        kept.delete(url);
        total -= blob.size;
    };

    const original = URL.createObjectURL;
    URL.createObjectURL = function createObjectURL(object) {
        const url = original.apply(this, arguments);
        try {
            // Sites often leave the type out, so an unnamed one is kept too; the extension checks the content.
            const maybePdf = object instanceof Blob
                && /^(application\/(x-)?pdf|application\/octet-stream|binary\/octet-stream)?(;|$)/i.test(object.type);
            if (maybePdf && object.size <= MAX_TOTAL_BYTES) {
                kept.set(url, object);
                total += object.size;
                while (total > MAX_TOTAL_BYTES) drop(kept.keys().next().value);
                setTimeout(drop, KEEP_MS, url);
            }
        } catch (e) {
            // Never disturb the page.
        }
        return url;
    };
})();
