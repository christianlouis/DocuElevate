// Page snapshot for "send this page": runs inside the page via chrome.scripting.executeScript.
// It must stay self-contained (no closures over extension code). It returns a standalone HTML
// document that DocuElevate's server turns into a PDF (Gotenberg/Chromium).
/* exported snapshotPage */

/**
 * Serialise the current page as one HTML file.
 * - Scripts, iframes, embeds and event handlers are removed.
 * - Stylesheets the page can read are inlined, with url(...) made absolute.
 * - Images the page can read are inlined as data: URLs; others keep an absolute URL.
 * - A <base> tag keeps every remaining link pointing at the original site.
 * @returns {{html: string, title: string, url: string}}
 */
function snapshotPage() {
    const MAX_INLINE_IMAGE_PIXELS = 4000 * 4000;
    const MAX_TOTAL_INLINE = 25 * 1024 * 1024;
    let inlined = 0;

    const absolute = (value, base) => {
        try {
            return new URL(value, base).href;
        } catch (e) {
            return value;
        }
    };
    const fixCssUrls = (css, base) => css.replace(/url\(\s*(['"]?)([^'")]+)\1\s*\)/g, (match, quote, ref) => {
        if (/^(data:|blob:|#)/i.test(ref)) return match;
        return `url("${absolute(ref, base)}")`;
    });

    // Collect readable CSS from the live document before cloning.
    const sheetCss = new Map();
    Array.from(document.styleSheets).forEach((sheet) => {
        try {
            const rules = Array.from(sheet.cssRules || []).map((r) => r.cssText).join('\n');
            sheetCss.set(sheet.ownerNode, fixCssUrls(rules, sheet.href || document.baseURI));
        } catch (e) {
            // Cross-origin stylesheet without CORS: keep the <link>, the server loads it.
        }
    });

    // Inline images from the live document (the clone has no decoded pixels).
    const imageData = new Map();
    Array.from(document.images).forEach((img) => {
        if (!img.complete || !img.naturalWidth) return;
        if (img.naturalWidth * img.naturalHeight > MAX_INLINE_IMAGE_PIXELS) return;
        try {
            const canvas = document.createElement('canvas');
            canvas.width = img.naturalWidth;
            canvas.height = img.naturalHeight;
            canvas.getContext('2d').drawImage(img, 0, 0);
            const data = canvas.toDataURL('image/png');
            if (inlined + data.length > MAX_TOTAL_INLINE) return;
            inlined += data.length;
            imageData.set(img, data);
        } catch (e) {
            // Cross-origin image: the canvas is tainted. Keep its absolute URL.
        }
    });

    const clone = document.documentElement.cloneNode(true);
    const liveEls = document.documentElement.querySelectorAll('*');
    const cloneEls = clone.querySelectorAll('*');
    for (let i = 0; i < liveEls.length && i < cloneEls.length; i++) {
        const live = liveEls[i];
        const copy = cloneEls[i];
        // Keep elements hidden that the page hides at runtime (menus, tooltips, dialogs).
        if (live.getClientRects().length === 0 && live.tagName !== 'BR' && !['HEAD', 'META', 'LINK', 'STYLE', 'TITLE',
            'BASE', 'SCRIPT', 'OPTION'].includes(live.tagName) && !live.closest('head')) {
            const style = getComputedStyle(live);
            if (style.display === 'none') {
                copy.setAttribute('style', `${copy.getAttribute('style') || ''};display:none !important`);
                continue;
            }
        }
        if (live.tagName === 'IMG') {
            copy.removeAttribute('srcset');
            copy.removeAttribute('loading');
            copy.setAttribute('src', imageData.get(live) || absolute(live.currentSrc || live.src, document.baseURI));
        } else if ((live.tagName === 'STYLE' || live.tagName === 'LINK') && sheetCss.has(live)) {
            const style = document.createElement('style');
            style.textContent = sheetCss.get(live);
            if (live.media) style.setAttribute('media', live.media);
            copy.replaceWith(style);
        } else if (live.tagName === 'INPUT' && live.type !== 'password' && live.type !== 'hidden') {
            if (live.type === 'checkbox' || live.type === 'radio') {
                if (live.checked) copy.setAttribute('checked', '');
                else copy.removeAttribute('checked');
            } else {
                copy.setAttribute('value', live.value);
            }
        } else if (live.tagName === 'TEXTAREA') {
            copy.textContent = live.value;
        } else if (live.tagName === 'CANVAS') {
            try {
                const img = document.createElement('img');
                img.src = live.toDataURL('image/png');
                img.width = live.width;
                img.height = live.height;
                copy.replaceWith(img);
            } catch (e) {
                // Tainted canvas: leave it empty.
            }
        }
    }

    // Drop active content and anything that would only work inside the original page.
    clone.querySelectorAll('script, noscript, iframe, frame, object, embed, template, link[rel="preload"], '
        + 'link[rel="prefetch"], link[rel="modulepreload"], meta[http-equiv]').forEach((el) => el.remove());
    clone.querySelectorAll('input[type="password"]').forEach((el) => el.removeAttribute('value'));
    clone.querySelectorAll('*').forEach((el) => {
        Array.from(el.attributes).forEach((attr) => {
            if (/^on/i.test(attr.name)) el.removeAttribute(attr.name);
            else if (/^\s*javascript:/i.test(attr.value)) el.removeAttribute(attr.name);
        });
    });

    let head = clone.querySelector('head');
    if (!head) {
        head = document.createElement('head');
        clone.insertBefore(head, clone.firstChild);
    }
    head.querySelectorAll('base, meta[charset]').forEach((el) => el.remove());
    const base = document.createElement('base');
    base.href = document.baseURI;
    const charset = document.createElement('meta');
    charset.setAttribute('charset', 'utf-8');
    head.prepend(charset, base);

    const doctype = document.doctype ? '<!DOCTYPE html>\n' : '';
    return { html: doctype + clone.outerHTML, title: document.title || '', url: location.href };
}

if (typeof module !== 'undefined' && module.exports) module.exports = { snapshotPage };
