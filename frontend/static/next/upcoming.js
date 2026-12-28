// "What is coming up" of the new interface (#1861). A line goes away at once and is sent when the time to take it back
// is over; see ui.later() in app.js.
(function () {
  'use strict';

  const page = document.getElementById('due');
  const { ui } = window;

  function settle(line, status) {
    const group = line.closest('section');
    const place = line.nextElementSibling;
    const next = place || line.previousElementSibling
      || [...document.querySelectorAll('#due section:not([hidden]) li')].find((one) => one !== line && one.checkVisibility());
    const count = group.querySelector('[data-count]');
    const list = line.parentElement;
    const show = (visible) => {
      if (line.hidden === visible) count.textContent = Number(count.textContent) + (visible ? 1 : -1);
      line.hidden = !visible;
      group.hidden = !list.querySelector('li:not([hidden])');
      document.getElementById('nothing').hidden = Boolean(page.querySelector('section:not([hidden])'));
    };
    show(false);
    (next && !next.hidden ? next.querySelector('a') : page.querySelector('h1')).focus();
    const said = page.dataset[{ done: 'saidDone', dismissed: 'saidDismissed', open: 'saidOpen' }[status]];
    ui.later(said.replace('{label}', () => line.dataset.label), {
      path: `/api/facts/${encodeURIComponent(line.dataset.fact)}`,
      method: 'PATCH',
      body: { status },
      back: (error) => {
        if (error?.status === 404) return true; // the letter is gone, and so is the line
        show(true);
        if (error) ui.notice(document.body.dataset.error);
        else line.querySelector('a').focus();
        return false;
      },
    });
  }

  // ── Regular mail that did not arrive (#1947) ──
  function reply(line, button) {
    const box = line.closest('section, details');
    const next = line.nextElementSibling || line.previousElementSibling;
    const show = (visible) => {
      line.hidden = !visible;
      box.hidden = !box.querySelector('li:not([hidden])');
      document.getElementById('nothing').hidden = Boolean(page.querySelector('section:not([hidden])'));
    };
    show(false);
    (next && !next.hidden ? next.querySelector('a, button') : page.querySelector('h1')).focus();
    ui.later(button.dataset.said.replace('{label}', () => line.dataset.label), {
      path: `/api/regular-mail/${encodeURIComponent(line.dataset.hint)}/answer`,
      body: { answer: button.dataset.answer },
      back: (error) => {
        if (error?.status === 404) return true; // the letter arrived or is gone, and so is the question
        show(true);
        if (error) ui.notice(document.body.dataset.error);
        else button.focus();
        return false;
      },
    });
  }

  // ── Paying with the banking app ──
  let paying = null;

  async function pay(line) {
    let data;
    try {
      data = await ui.api(`/api/facts/${encodeURIComponent(line.dataset.fact)}/payment`);
    } catch {
      ui.notice(document.body.dataset.error);
      return;
    }
    paying = line;
    const body = document.getElementById('pay-body');
    const code = document.getElementById('pay-code');
    const why = document.getElementById('pay-why');
    code.hidden = !data.qr;
    if (data.qr) code.src = data.qr;
    else code.removeAttribute('src');
    why.hidden = Boolean(data.qr);
    why.textContent = data.qr ? '' : body.dataset[data.qr_unavailable] || body.dataset.default;
    const values = { ...data, amount: line.querySelector('.sum')?.textContent };
    body.querySelectorAll('[data-value]').forEach((row) => {
      const value = values[row.dataset.value];
      row.hidden = !value;
      row.querySelector('dd').textContent = value || '';
    });
    ui.open('pay');
  }

  // A question about an open invoice leads straight to its code: /upcoming?pay=<fact>.
  const wanted = new URLSearchParams(window.location.search).get('pay');
  if (wanted) {
    const line = [...document.querySelectorAll('#due [data-fact]')].find((one) => one.dataset.fact === wanted);
    if (line?.querySelector('[data-pay]')) {
      const fold = line.closest('details.fold');
      if (fold) fold.open = true;
      pay(line);
    }
  }

  document.addEventListener('click', async (event) => {
    const copy = event.target.closest('[data-copy]');
    if (copy) {
      try {
        await navigator.clipboard.writeText(copy.closest('[data-value]').querySelector('dd').textContent);
        const { textContent } = copy;
        copy.textContent = copy.dataset.done; // the strip would lie behind the dialog
        setTimeout(() => { copy.textContent = textContent; }, 2000);
      } catch { /* clipboard blocked: the value stands next to the button */ }
      return;
    }
    if (event.target.closest('#pay-done')) {
      document.getElementById('pay').close();
      settle(paying, 'done');
      return;
    }
    const button = event.target.closest('#due button');
    if (!button) return;
    if (button.dataset.answer) {
      reply(button.closest('[data-hint]'), button);
      return;
    }
    const line = button.closest('[data-fact]');
    if ('pay' in button.dataset) pay(line);
    else settle(line, button.dataset.status);
  });
})();
