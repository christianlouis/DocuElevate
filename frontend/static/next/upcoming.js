// "What is coming up" of the new interface (#1861). A line goes away at once and is sent when the time to take it back
// is over; see ui.later() in app.js.
(function () {
  'use strict';

  const page = document.getElementById('due');
  const { ui } = window;

  // ── What is due now comes in blocks of ten; later dates stay folded and are no part of them ──
  const bar = document.getElementById('due-progress');
  const block = ui.block('due');
  const due = bar ? [...page.querySelectorAll('[data-group="overdue"] li, [data-group="this_week"] li')] : [];
  const gone = new Set(); // lines answered on this page

  /** Show the rest of the block; what comes after it waits. Return how the block stands. */
  function drawBlock() {
    if (!bar) return null;
    const open = due.filter((line) => !gone.has(line));
    const now = block.show(bar, open.length);
    bar.hidden = now.size < 2;
    open.forEach((line, place) => { line.hidden = place >= now.left; });
    due.forEach((line) => {
      const group = line.closest('section');
      const shown = group.querySelectorAll('li:not([hidden])').length;
      group.hidden = !shown;
      group.querySelector('[data-count]').textContent = shown; // what is in this block, not what comes after it
    });
    document.getElementById('due-done').hidden = now.left > 0 || !now.following; // the last block ends the list itself
    const more = document.getElementById('due-next');
    more.textContent = now.following === 1 ? more.dataset.one : more.dataset.many.replace('{count}', now.following);
    return now;
  }

  // ── The calendar: a day shows its tasks below the month ──
  const month = page.querySelector('.month');

  /** Show the tasks of one day, or that none of them is open any more. */
  function pick(day) {
    month.querySelectorAll('button.day').forEach((one) => one.setAttribute('aria-pressed', one.dataset.day === day));
    page.querySelectorAll('[data-tasks]').forEach((one) => {
      one.hidden = one.dataset.tasks !== day || !one.querySelector('li:not([hidden])');
    });
    document.getElementById('nothing').hidden = Boolean(page.querySelector('[data-tasks]:not([hidden])'));
    const address = new URL(window.location.href); // so that the way back from a letter leads to this day
    address.searchParams.set('month', month.dataset.month);
    address.searchParams.set('day', day);
    window.history.replaceState(window.history.state, '', address);
  }

  /** Bring the day of `line` up to date in the month: three tasks by name, or two and how many more. */
  function drawDay(line) {
    const { tasks } = line.closest('[data-tasks]').dataset;
    const cell = month.querySelector(`[data-day="${tasks}"]`);
    const open = new Set([...line.parentElement.querySelectorAll(':scope > li:not([hidden])')].map((one) => one.dataset.fact));
    const entries = [...cell.querySelectorAll('[data-entry]')].filter((one) => open.has(one.dataset.entry));
    const named = entries.length > 3 ? 2 : 3;
    cell.querySelectorAll('[data-entry]').forEach((one) => {
      const place = entries.indexOf(one);
      one.hidden = place < 0 || place >= named;
    });
    const more = cell.querySelector('[data-more]');
    more.hidden = entries.length <= named;
    more.textContent = `+${entries.length - named}`;
    const howMany = cell.querySelector('[data-howmany]');
    howMany.hidden = !entries.length;
    howMany.textContent = entries.length;
    howMany.classList.toggle('late', entries.some((one) => one.classList.contains('late')));
  }

  if (month) {
    const { lang } = document.documentElement;
    month.querySelectorAll('[data-weekday]').forEach((head) => {
      const day = new Date(`${head.dataset.weekday}T12:00:00`);
      head.textContent = day.toLocaleDateString(lang, { weekday: 'short' });
      head.abbr = day.toLocaleDateString(lang, { weekday: 'long' });
    });
    month.addEventListener('click', (event) => {
      const day = event.target.closest('button.day');
      if (day) pick(day.dataset.day);
    });
  }

  function settle(line, status) {
    const group = line.closest('section');
    const shown = [...page.querySelectorAll('li[data-fact]')].filter((one) => one.checkVisibility());
    const next = shown[shown.indexOf(line) + 1] || shown[shown.indexOf(line) - 1];
    const counted = due.includes(line);
    const count = group.querySelector('[data-count]');
    const list = line.parentElement;
    const show = (visible) => {
      if (line.hidden === visible) count.textContent = Number(count.textContent) + (visible ? 1 : -1);
      line.hidden = !visible;
      group.hidden = !list.querySelector('li:not([hidden])');
      if (counted) {
        gone[visible ? 'delete' : 'add'](line);
        block.add(visible ? -1 : 1);
        drawBlock();
      }
      if (month) {
        drawDay(line);
        if (visible) pick(group.dataset.tasks); // taken back while another day was open
      }
      document.getElementById('nothing').hidden = Boolean(page.querySelector('section:not([hidden])'));
    };
    show(false);
    const finished = counted && !document.getElementById('due-done').hidden;
    (finished ? document.querySelector('#due-done strong')
      : next && !next.hidden ? next.querySelector('.info') : page.querySelector('h1')).focus();
    const said = page.dataset[{ done: 'saidDone', dismissed: 'saidDismissed', open: 'saidOpen' }[status]];
    ui.later(said.replace('{label}', () => line.dataset.label), {
      path: line.dataset.own ? `/api/own-dates/${Number(line.dataset.own)}` : `/api/facts/${encodeURIComponent(line.dataset.fact)}`,
      method: 'PATCH',
      body: { status },
      back: (error) => {
        if (error?.status === 404) return true; // the letter is gone, and so is the line
        show(true);
        if (error) ui.notice(document.body.dataset.error);
        else line.querySelector('.info').focus();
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
    if (due.includes(line)) due.unshift(...due.splice(due.indexOf(line), 1)); // part of this block, however far down
    if (line?.querySelector('[data-pay]')) {
      const fold = line.closest('details.fold');
      if (fold) fold.open = true;
      pay(line);
    }
  }

  drawBlock();
  document.getElementById('due-next')?.addEventListener('click', async () => {
    await ui.settled();
    if (block.state(due.length - gone.size).left) return; // the last answer did not arrive and is open again
    block.restart();
    drawBlock();
    due.find((line) => !line.hidden && !gone.has(line))?.querySelector('.info').focus();
  });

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
    const button = event.target.closest('#due li button');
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
