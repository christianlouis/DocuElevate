/** Draws the invented letters of demo-data.mjs into store/letters/<language>-<id>.png. Needs Playwright. */
/* global __dirname */
const { chromium } = require("playwright");
const path = require("node:path");

const MARKS = {
  bolt: "M13 2 4 14h6l-1 8 9-12h-6z",
  tooth: "M7 3c-3 0-4 3-3.5 6S5 21 7.5 21 9 15 12 15s2 6 4.500 6S20 12 20.500 9 20 3 17 3c-2 0-3 1-5 1S9 3 7 3z",
  note: "M9 18a3 3 0 1 1-2-2.800V5l12-2v12a3 3 0 1 1-2-2.800V7L9 8.400z",
  house: "M12 3 2 12h3v9h5v-6h4v6h5v-9h3z",
  shield: "M12 2 4 5v6c0 5 3.500 9 8 11 4.500-2 8-6 8-11V5z",
  car: "M5 11l2-5h10l2 5 2 1v6h-3v2h-3v-2H9v2H6v-2H3v-6z",
  leaf: "M4 20C4 9 10 4 21 3c0 11-5 16-13 16l-2 2z",
  book: "M4 4h7a1 1 0 0 1 1 1v15a2 2 0 0 0-2-1H4zM20 4h-7a1 1 0 0 0-1 1v15a2 2 0 0 1 2-1h6z",
};
const TEXT = {
  de: {
    to: ["Anna Sonntag", "Gartenweg 7", "12345 Neustadt"], family: "Familie Sonntag", hello: "Guten Tag,", bye: "Mit freundlichen Grüßen", sum: "Gesamt",
    body: "vielen Dank für Ihr Vertrauen. In diesem Schreiben finden Sie alle Angaben auf einen Blick. Wenn Sie Fragen haben, rufen Sie uns an oder schreiben Sie uns. Wir helfen gern weiter.",
    more: "Bitte bewahren Sie dieses Schreiben für Ihre Unterlagen auf.",
  },
  en: {
    to: ["Anna Sonntag", "7 Garden Way", "Newtown"], family: "The Sonntag family", hello: "Hello,", bye: "Kind regards", sum: "Total",
    body: "Thank you for your trust. This letter shows all the details at a glance. If you have any questions, please call us or write to us. We are happy to help.",
    more: "Please keep this letter for your records.",
  },
};

(async () => {
  const { LETTERS } = await import("./demo-data.mjs");
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 840, height: 1188 } });
  for (const [lang, letters] of Object.entries(LETTERS)) {
    const text = TEXT[lang];
    for (const letter of letters) {
      const to = letter.who ? text.to : [text.family, ...text.to.slice(1)];
      await page.setContent(`<body style="margin:0;background:#fff;color:#1b2b3f;font:24px/1.5 'Inter','Liberation Sans',sans-serif">
        <div style="padding:64px 68px"><div style="display:flex;gap:22px;align-items:center;color:${letter.color}">
        <svg width="84" height="84" viewBox="0 0 24 24"><path fill="currentColor" d="${MARKS[letter.mark]}"/></svg>
        <b style="font-size:36px;line-height:1.15">${letter.from}</b></div>
        <p style="margin:64px 0 72px">${to.join("<br>")}</p>
        <h1 style="font-size:38px;line-height:1.2;margin:0 0 28px">${letter.title}</h1>
        <p>${text.hello}</p><p>${text.body}</p>
        ${letter.amount ? `<div style="display:flex;justify-content:space-between;background:${letter.color}1c;padding:20px 24px;margin:32px 0;font-size:30px;font-weight:700"><span>${text.sum}</span><span>${letter.amount}</span></div>` : ""}
        <p>${text.more}</p><p>${text.bye}<br>${letter.from}</p></div></body>`);
      await page.screenshot({ path: path.join(__dirname, "letters", `${lang}-${letter.id}.png`) });
    }
  }
  await browser.close();
})();
