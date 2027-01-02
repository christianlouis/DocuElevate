// Renders the Chrome Web Store screenshots (1280x800, German and English) from the real popup.
// Everything shown is invented. Run: node browser-extension/store/screenshots.js   (needs Playwright)
const fs = require('fs');
const http = require('http');
const path = require('path');
const { chromium } = require('playwright');

const BASE = path.join(__dirname, '..');
const PORT = 8977;
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png' };

const MISSING = {
    de: [
        ['Rechnung Strom', 'Stadtwerke Musterstadt', '2026-12-02', 'Postfach, dann Rechnungen'],
        ['Beitragsrechnung', 'Musterversicherung', '2026-12-10', ''],
        ['Spendenbescheinigung', 'Tierheim Musterstadt', '2026', ''],
    ],
    en: [
        ['Electricity bill', 'Example City Power', '2026-12-02', 'Mailbox, then Bills'],
        ['Insurance invoice', 'Example Insurance', '2026-12-10', ''],
        ['Donation receipt', 'Example Animal Shelter', '2026', ''],
    ],
};

const rows = (list) => `<table>${list.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</table>`;
const paper = (html) => `<div class="pdf"><div class="paper">${html}</div></div>`;
const portal = (name, html) => `<div class="site"><div class="bar">${name}</div><div class="body">${html}</div></div>`;

const PAGES = {
    de: {
        invoice: paper(`<b class="co">Stadtwerke Musterstadt</b><p>Erika Beispiel<br>Gartenweg 4<br>12345 Musterstadt</p>
            <h3>Rechnung Strom, Dezember 2026</h3><p>Kundennummer 100200 · 2. Dezember 2026</p>
            ${rows([['Verbrauch 241 kWh', '72,30 €'], ['Grundpreis', '11,70 €'], ['<b>Gesamt</b>', '<b>84,00 €</b>']])}
            <p>Den Betrag buchen wir am 15. Dezember 2026 ab.</p>`),
        bills: portal('Stadtwerke Musterstadt', `<h3>Deine Rechnungen</h3>${rows([
            ['Dezember 2026', '84,00 €', '<a>PDF herunterladen</a>'], ['November 2026', '84,00 €', '<a>PDF herunterladen</a>'],
            ['Oktober 2026', '84,00 €', '<a>PDF herunterladen</a>'], ['September 2026', '79,50 €', '<a>PDF herunterladen</a>']])}`),
        mailbox: portal('Musterbank', `<h3>Postfach</h3>${rows([
            ['Kontoauszug Dezember 2026', '<a>PDF öffnen</a>'], ['Kontoauszug November 2026', '<a>PDF öffnen</a>'],
            ['Jahressteuerbescheinigung', '<a>PDF öffnen</a>'], ['Neue Bedingungen', '<a>PDF öffnen</a>']])}`),
        booking: portal('Hotel Beispiel', `<h3>Deine Buchung ist bestätigt</h3><p>Buchungsnummer MUSTER-4711</p>${rows([
            ['Anreise', '12. März 2027'], ['Abreise', '14. März 2027'], ['Zimmer', 'Doppelzimmer'], ['<b>Preis</b>', '<b>198,00 €</b>']])}
            <p>Bitte hebe diese Seite als Beleg auf.</p>`),
        tokens: portal('DocuElevate', `<h3>API-Tokens</h3><p>Erstelle hier einen Token für die Erweiterung und kopiere ihn.</p>
            ${rows([['Browser-Erweiterung', 'Lesen und Hochladen', 'heute']])}`),
    },
    en: {
        invoice: paper(`<b class="co">Example City Power</b><p>Erin Example<br>4 Garden Lane<br>Example City</p>
            <h3>Electricity bill, December 2026</h3><p>Customer number 100200 · 2 December 2026</p>
            ${rows([['Usage 241 kWh', '€72.30'], ['Standing charge', '€11.70'], ['<b>Total</b>', '<b>€84.00</b>']])}
            <p>We will collect this amount on 15 December 2026.</p>`),
        bills: portal('Example City Power', `<h3>Your bills</h3>${rows([
            ['December 2026', '€84.00', '<a>Download PDF</a>'], ['November 2026', '€84.00', '<a>Download PDF</a>'],
            ['October 2026', '€84.00', '<a>Download PDF</a>'], ['September 2026', '€79.50', '<a>Download PDF</a>']])}`),
        mailbox: portal('Example Bank', `<h3>Mailbox</h3>${rows([
            ['Statement December 2026', '<a>Open PDF</a>'], ['Statement November 2026', '<a>Open PDF</a>'],
            ['Annual tax certificate', '<a>Open PDF</a>'], ['New terms', '<a>Open PDF</a>']])}`),
        booking: portal('Example Hotel', `<h3>Your booking is confirmed</h3><p>Booking number SAMPLE-4711</p>${rows([
            ['Arrival', '12 March 2027'], ['Departure', '14 March 2027'], ['Room', 'Double room'], ['<b>Price</b>', '<b>€198.00</b>']])}
            <p>Please keep this page as your receipt.</p>`),
        tokens: portal('DocuElevate', `<h3>API tokens</h3><p>Create a token for the extension here and copy it.</p>
            ${rows([['Browser extension', 'Read and upload', 'today']])}`),
    },
};

// name, page behind the popup, address, headline per language, state of the popup
const SHOTS = [
    { name: '1-send', page: 'invoice', url: 'https://portal.example/bill-2026-12.pdf', pdf: { de: 'Rechnung-2026-12.pdf', en: 'bill-2026-12.pdf' },
        title: { de: 'Ein Klick, und das PDF ist abgelegt', en: 'One click and the PDF is filed' } },
    { name: '2-missing', page: 'bills', url: 'https://portal.example/bills', card: '#statements-card', missing: true,
        title: { de: 'Sieh, was fehlt, und hol es gleich', en: 'See what is missing and fetch it' } },
    { name: '3-auto', page: 'mailbox', url: 'https://bank.example/mailbox', card: '.card:has(#auto-send)', auto: true,
        title: { de: 'Automatisch, nur von deinen Seiten', en: 'Automatic if you like, only from your sites' } },
    { name: '4-page', page: 'booking', url: 'https://hotel.example/booking',
        title: { de: 'Ganze Webseiten als PDF aufheben', en: 'Keep whole web pages as PDF' } },
    { name: '5-setup', page: 'tokens', url: 'https://docs.example.com/api-tokens', setup: true,
        title: { de: 'Nur dein eigener Server, niemand sonst', en: 'Only your own server, nobody else' } },
];

/** Stands in for the extension API inside the popup page. */
function fakeChrome({ messages, lang, shot, missing }) {
    const area = (data) => ({
        get: async (keys) => (keys && typeof keys === 'object' && !Array.isArray(keys) ? { ...keys, ...data }
            : Object.fromEntries([].concat(keys || Object.keys(data)).filter((k) => k in data).map((k) => [k, data[k]]))),
        set: async (values) => { Object.assign(data, values); },
        remove: async (keys) => [].concat(keys).forEach((k) => delete data[k]),
    });
    const nothing = { addListener() {} };
    const local = { serverUrl: 'https://docs.example.com', apiToken: 'sample-token-000000' };
    if (shot.auto) Object.assign(local, { autoSend: true, autoDownloads: true, autoDomains: ['bank.example', 'power.example', 'insurance.example'] });
    window.chrome = {
        i18n: {
            getMessage: (key, subs = []) => (messages[key] ? messages[key].message.replace(/\$([A-Z]+)\$/g, (_, n) => [].concat(subs)[n.length === 1 ? n.charCodeAt(0) - 65 : 0] ?? '') : ''),
            getUILanguage: () => lang,
        },
        storage: { local: area(local), sync: area({}), session: area({}), onChanged: nothing },
        tabs: { query: async () => [{ id: 1, url: shot.url, title: 'Example' }], create: async () => {} },
        permissions: { request: async () => true, contains: async () => true },
        runtime: {
            onMessage: nothing, getURL: (p) => p,
            sendMessage: async ({ type }) => {
                if (type === 'GET_TAB_PDF') return { success: true, data: { pdfUrl: shot.pdf ? `https://portal.example/${shot.pdf[lang]}` : '' } };
                if (type === 'LIST_MISSING') {
                    return { success: true, data: window.DocuElevateStatements.missingRows(missing.map(([title, sender, period, hint], i) => ({
                        key: `mail:${i}`, source: 'mail', title, sender, period, hint, url: 'https://portal.example/bills' }))) };
                }
                return { success: true, data: [] };
            },
        },
    };
}

const FONT = `@font-face{font-family:Head;src:url(/font/familjen-grotesk-latin-wght-normal.woff2);font-weight:400 700}
@font-face{font-family:Inter;src:url(/font/inter-latin-wght-normal.woff2);font-weight:100 900}`;

const frame = (shot, lang, popup) => `<!DOCTYPE html><html lang="${lang}"><meta charset="utf-8"><style>${FONT}
*{box-sizing:border-box;margin:0}body{width:1280px;height:800px;overflow:hidden;background:#cde6fc;font-family:Inter;color:#12203f}
.head{display:flex;align-items:center;justify-content:space-between;height:138px;padding:0 64px}
h1{font:700 46px/1.1 Head;letter-spacing:-.5px}.head div{display:flex;align-items:center;gap:10px;font:700 24px Head;color:#1e40af}
.win{position:absolute;left:64px;top:138px;width:1152px;height:680px;background:#fff;border-radius:14px 14px 0 0;box-shadow:0 12px 40px #1e40af40;overflow:hidden}
.url{height:56px;background:#e8edf3;display:flex;align-items:center;gap:14px;padding:0 18px}.url i{width:12px;height:12px;border-radius:50%}
.url span{flex:1;background:#fff;border-radius:16px;padding:7px 16px;font-size:15px;color:#4b5563}
.url b{border:2px solid #2563eb;border-radius:8px;padding:3px;line-height:0;background:#fff}
.pdf{background:#525659;height:624px;padding:26px 0 0 90px}.paper{background:#fff;width:560px;height:640px;padding:44px 48px;font-size:16px;line-height:1.5}
.co{font-size:22px;color:#0f766e}h3{font-size:24px;margin:22px 0 12px}p{margin:12px 0}table{width:100%;border-collapse:collapse}td{padding:13px 4px;border-bottom:1px solid #e5e7eb}td:last-child{text-align:right}
a{color:#1d4ed8;text-decoration:underline}.site{height:624px;background:#f5f7fa}.bar{background:#0f766e;color:#fff;font:700 22px Inter;padding:18px 44px}
.own{background:#1e40af}.body{width:640px;margin:26px 0 0 44px;padding:8px 32px 28px;background:#fff;border-radius:12px;font-size:17px}
.pop{position:absolute;right:88px;top:200px;width:414px;border-radius:10px;box-shadow:0 14px 44px #0006;display:block}
</style><div class="head"><h1>${shot.title[lang]}</h1><div><img src="/icons/icon48.png" width="36">DocuElevate</div></div>
<div class="win"><div class="url"><i style="background:#f87171"></i><i style="background:#fbbf24"></i><i style="background:#34d399"></i>
<span>${shot.pdf ? `portal.example/${shot.pdf[lang]}` : shot.url.replace('https://', '')}</span><b><img src="/icons/icon32.png" width="24"></b></div>
${PAGES[lang][shot.page].replace('class="bar"', shot.setup ? 'class="bar own"' : 'class="bar"')}</div><img class="pop" src="data:image/png;base64,${popup}"></html>`;

(async () => {
    let html = '';
    const server = http.createServer((req, res) => {
        const name = decodeURIComponent(req.url.split('?')[0]);
        if (name === '/frame') { res.writeHead(200, { 'Content-Type': 'text/html' }); res.end(html); return; }
        const file = name.startsWith('/font/') ? path.join(BASE, '../frontend/static/fonts', path.basename(name)) : path.join(BASE, name);
        if (!file.startsWith(path.join(BASE, '..')) || !fs.existsSync(file)) { res.writeHead(404); res.end(); return; }
        res.writeHead(200, { 'Content-Type': MIME[path.extname(file)] || 'application/octet-stream' });
        res.end(fs.readFileSync(file));
    }).listen(PORT, '127.0.0.1');
    for (const lang of ['de', 'en']) {
        // The language of Chrome's own controls (month, file choice) comes from the environment.
        const browser = await chromium.launch({ env: { ...process.env, LANGUAGE: lang }, args: [`--lang=${lang}`] });
        try {
            const messages = JSON.parse(fs.readFileSync(path.join(BASE, '_locales', lang, 'messages.json')));
            for (const shot of SHOTS) {
                // Chrome shows at most 600 px of a popup.
                const popup = await browser.newPage({ viewport: { width: 360, height: 518 }, deviceScaleFactor: 2, locale: lang });
                popup.on('pageerror', (error) => { throw error; });
                await popup.addInitScript(fakeChrome, { messages, lang, shot, missing: MISSING[lang] });
                await popup.goto(`http://127.0.0.1:${PORT}/popup/popup.html`);
                await popup.addStyleTag({ content: `${FONT} body{font-family:Inter!important}::-webkit-scrollbar{display:none}` });
                await popup.waitForTimeout(300);
                if (shot.missing) { await popup.click('#missing-load'); await popup.click('#statement-open'); await popup.waitForTimeout(300); }
                if (shot.setup) await popup.click('#toggle-settings');
                if (shot.card) await popup.evaluate((css) => { window.scrollTo(0, document.querySelector(css).offsetTop - 14); }, shot.card);
                // The bundled Chromium has only English texts for the file field; this is what a German Chrome shows.
                if (lang === 'de') {
                    await popup.evaluate(() => {
                        const field = document.querySelector('#statement-file');
                        const copy = document.createElement('div');
                        copy.innerHTML = '<button type="button" style="font:13.33px Arial">Datei auswählen</button> <span style="font:13.33px Arial">Keine ausgewählt</span>';
                        field.replaceWith(copy);
                    });
                }
                const height = await popup.evaluate(() => Math.min(518, Math.ceil(document.querySelector('main').getBoundingClientRect().height)));
                await popup.mouse.move(0, 0);
                const image = await popup.screenshot({ clip: { x: 0, y: 0, width: 360, height } });
                await popup.close();
                html = frame(shot, lang, image.toString('base64'));
                const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
                await page.goto(`http://127.0.0.1:${PORT}/frame`);
                await page.evaluate(() => document.fonts.ready);
                await page.screenshot({ path: path.join(__dirname, `screenshot-${shot.name}-${lang}.png`) });
                await page.close();
            }
        } finally {
            await browser.close();
        }
    }
    server.close();
})();
