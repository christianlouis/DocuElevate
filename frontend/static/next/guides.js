// A contract with its terms, the move, the new address, the first tax return (#2147) and the tip on the start page.
// The server computes every date. Text goes into the page through textContent.
(function () {
  'use strict';

  const { ui } = window;
  const { lang } = document.documentElement;
  const wrong = document.getElementById('wrong');

  const say = (text, values) => Object.entries(values).reduce((all, [key, value]) => all.replace(`{${key}}`, () => value), text);
  const shown = (day) => new Date(`${day}T12:00:00`).toLocaleDateString(lang, { day: 'numeric', month: 'long', year: 'numeric' });
  const number = (value) => (value === '' ? null : Number(value));

  /** Run a step with its button switched off; an error stands on the page. */
  async function run(button, step) {
    if (wrong) wrong.textContent = '';
    if (button) button.disabled = true;
    try {
      await step();
    } catch {
      if (wrong) wrong.textContent = document.body.dataset.error;
      else ui.notice(document.body.dataset.error);
      if (button) button.disabled = false;
    }
  }

  // ── A contract and until when it has to be cancelled ──
  const terms = document.getElementById('terms');
  if (terms) {
    const field = terms.elements;
    const usual = JSON.parse(terms.dataset.usual);
    const result = document.getElementById('result');
    const offer = document.getElementById('usual');
    let asked = 0;

    const values = () => ({
      start_date: field.start_date.value || null,
      term_months: number(field.term_months.value),
      notice_count: number(field.notice_count.value),
      notice_unit: field.notice_count.value === '' ? null : field.notice_unit.value,
      renewal_months: number(field.renewal_months.value),
    });
    const tell = (title, text) => {
      result.hidden = !title;
      result.querySelector('strong').textContent = title;
      result.querySelector('span').textContent = text;
    };

    const compute = async () => {
      offer.hidden = !usual[field.category.value] || field.term_months.value !== '' || field.notice_count.value !== '';
      const mine = ++asked;
      let found = { known: false };
      if (field.notice_count.value !== '') {
        try {
          found = await ui.api('/api/contracts/terms', { method: 'POST', body: values() });
        } catch { /* half a date while typing: the result stays empty */ }
      }
      if (mine !== asked) return; // a later answer is on its way
      if (!found.known) tell('', '');
      else if (found.any_time) tell(result.dataset.any, result.dataset.anyWhy);
      else tell(say(result.dataset.until, { date: shown(found.cancel_by) }), say(result.dataset.why, { date: shown(found.ends_on) }));
    };

    /** Return the last day to withdraw, counted from the day the contract was made. */
    const withdrawUntil = () => {
      if (!field.concluded_on.value) return null;
      const day = new Date(`${field.concluded_on.value}T12:00:00Z`);
      if (Number.isNaN(day.getTime())) return null;
      day.setUTCDate(day.getUTCDate() + Number(terms.dataset.withdraw));
      return day.toISOString().slice(0, 10);
    };
    const withdraw = () => {
      const line = document.getElementById('withdraw');
      const until = withdrawUntil();
      const now = new Date();
      const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
      line.textContent = until ? say(until < today ? line.dataset.over : line.dataset.until, { date: shown(until) }) : '';
    };

    let waiting;
    terms.addEventListener('input', () => {
      clearTimeout(waiting);
      waiting = setTimeout(compute, 250);
      withdraw();
    });
    offer.querySelector('button').addEventListener('click', () => {
      const one = usual[field.category.value];
      field.term_months.value = one.term;
      field.notice_count.value = one.count;
      field.notice_unit.value = one.unit;
      field.renewal_months.value = one.renewal || '';
      compute();
      (field.start_date.value ? result : field.start_date).focus?.();
    });
    terms.addEventListener('submit', (event) => {
      event.preventDefault();
      run(terms.querySelector('[type=submit]'), async () => {
        const price = field.price.value.trim().replace(/\s|€/g, '').replace(/\.(?=\d{3}(\D|$))/g, '').replace(',', '.');
        const cents = price ? Math.round(Number(price) * 100) : null;
        if (price && !(cents >= 0)) throw new Error('price');
        const body = {
          provider: field.provider.value.trim(),
          category: field.category.value || null,
          price_cents: cents,
          period: cents === null ? null : field.period.value,
          withdraw_until: withdrawUntil(),
          ...values(),
        };
        const { id } = terms.dataset;
        await ui.api(id ? `/api/contracts/${Number(id)}` : '/api/contracts', { method: id ? 'PATCH' : 'POST', body });
        location.assign('/contracts');
      });
    });
    compute();
    withdraw();
  }

  // ── Work expenses against the flat rate ──
  const work = document.getElementById('work');
  work?.addEventListener('input', () => {
    const rates = JSON.parse(work.dataset.rates);
    const value = (name) => Math.max(0, Number(work.elements[name].value) || 0);
    const km = Math.floor(value('km')); // only whole kilometres count
    const way = value('days') * (Math.min(km, 20) * rates.near + Math.max(0, km - 20) * rates.far);
    const sum = way + Math.min(value('home') * rates.home, rates.home_most) + value('other') * 100;
    const euro = (cents) => new Intl.NumberFormat(lang, { style: 'currency', currency: 'EUR' }).format(cents / 100);
    const box = document.getElementById('work-result');
    box.hidden = !sum;
    box.querySelector('strong').textContent = euro(sum);
    box.querySelector('span').textContent = say(sum > rates.flat ? work.dataset.more : work.dataset.less, { amount: euro(Math.abs(sum - rates.flat)) });
  });
  work?.addEventListener('submit', (event) => event.preventDefault());

  // ── The move and the new address ──
  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form.matches('[data-move-day], [data-new-address], [data-own-date]')) return;
    event.preventDefault();
    const body = Object.fromEntries(new FormData(form));
    run(form.querySelector('[type=submit]'), async () => {
      if ('moveDay' in form.dataset) await ui.api('/api/move', { method: 'PUT', body });
      else if ('ownDate' in form.dataset) await ui.api('/api/own-dates', { method: 'POST', body });
      else await ui.api('/api/move/address', { method: 'PUT', body });
      location.reload();
    });
  });

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-date], [data-sender], [data-tell], [data-remind], [data-cancel], [data-move-forget], [data-copy-address], [data-tip-close], [data-tips-off], [data-tips-on], [data-tip-go]');
    if (!button) return;
    const { date, sender, tell, remind, status, cancel } = button.dataset;
    const reload = () => location.reload();
    if (date) run(button, () => ui.api(`/api/own-dates/${Number(date)}`, { method: 'PATCH', body: { status } }).then(reload));
    else if (sender) run(button, () => ui.api('/api/move/senders', { method: 'PATCH', body: { key: sender, status: status || null } }).then(reload));
    else if (tell || cancel) {
      run(button, async () => {
        const draft = tell
          ? await ui.api('/api/move/letters', { method: 'POST', body: { key: tell } })
          : await ui.api('/api/reply-drafts', { method: 'POST', body: { kind: 'cancellation', contract_id: Number(cancel) } });
        location.assign(`/reply-drafts/${Number(draft.id)}`);
      });
    } else if ('remind' in button.dataset) {
      const { year } = document.getElementById('first-tax').dataset;
      run(button, () => ui.api(`/api/first-tax/${Number(year)}`, { method: 'PUT', body: { kind: remind || null } }).then(reload));
    } else if ('moveForget' in button.dataset) run(button, () => ui.api('/api/move', { method: 'DELETE' }).then(reload));
    else if ('tipsOn' in button.dataset) run(button, () => ui.api('/api/tips', { method: 'PUT', body: { on: true } }).then(reload));
    else if ('copyAddress' in button.dataset) {
      navigator.clipboard.writeText(button.dataset.copyAddress).then(() => ui.notice(button.dataset.done), () => ui.notice(document.body.dataset.error));
    } else {
      const tip = document.getElementById('tip');
      const off = 'tipsOff' in button.dataset;
      const sent = off
        ? ui.api('/api/tips', { method: 'PUT', body: { on: false }, keepalive: true })
        : ui.api(`/api/tips/${encodeURIComponent(tip.dataset.tip)}/close`, { method: 'POST', keepalive: true });
      if ('tipGo' in button.dataset) { // the link opens the page meanwhile
        sent.catch(() => { /* the tip comes back once more */ });
        return;
      }
      tip.hidden = true;
      sent.catch(() => { tip.hidden = false; ui.notice(document.body.dataset.error); });
    }
  });
})();
