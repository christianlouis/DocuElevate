// A contract with its terms, the first tax return (#2147) and the tip on the start page.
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
    } catch (error) {
      if (wrong) wrong.textContent = error.status === 409 && typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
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

    // What the letters of the contract say, each value with its sentence. Only empty fields are filled.
    const read = document.getElementById('read');
    const box = document.getElementById('found');
    const words = ({ date, months, count, unit }, name) => {
      if (name === 'start') return shown(date);
      if (name === 'notice' && count === 1) return box.dataset[`one_${unit}`];
      if (name === 'notice') return `${count} ${[...field.notice_unit.options].find((one) => one.value === unit).text}`;
      const option = [...field.renewal_months.options].find((one) => one.value === String(months || ''));
      return name === 'renewal' && option ? option.text : String(months);
    };
    const take = (found) => {
      const untouched = field.notice_count.value === '' && field.term_months.value === '';
      if (found.start && !field.start_date.value) field.start_date.value = found.start.date;
      if (found.term && field.term_months.value === '') field.term_months.value = found.term.months;
      if (found.notice && field.notice_count.value === '') {
        field.notice_count.value = found.notice.count;
        field.notice_unit.value = found.notice.unit;
      }
      if (found.renewal && untouched) {
        const value = String(found.renewal.months || '');
        if (![...field.renewal_months.options].some((one) => one.value === value)) {
          field.renewal_months.add(new Option(value, value));
        }
        field.renewal_months.value = value;
      }
      compute();
    };
    read?.addEventListener('click', () => run(read, async () => {
      const label = read.textContent;
      read.textContent = read.dataset.busy;
      try {
        const answer = await ui.api(`/api/contracts/${Number(terms.dataset.id)}/read-terms`, { method: 'POST' });
        const names = ['start', 'term', 'notice', 'renewal'].filter((name) => answer.found[name]);
        box.replaceChildren();
        box.hidden = false;
        if (!names.length) {
          box.textContent = box.dataset.none;
          return;
        }
        const list = document.createElement('dl');
        for (const name of names) {
          const title = document.createElement('dt');
          title.textContent = `${box.dataset[name]}: ${words(answer.found[name], name)}`;
          const quote = document.createElement('dd');
          quote.className = 'quote';
          quote.textContent = answer.found[name].quote;
          list.append(title, quote);
        }
        const from = document.createElement('a');
        from.className = 'link';
        from.href = `/files/${Number(answer.file_id)}`;
        from.textContent = say(box.dataset.from, { title: answer.title });
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'primary';
        button.textContent = box.dataset.take;
        button.addEventListener('click', () => { take(answer.found); button.remove(); });
        box.append(list, from, document.createElement('br'), button);
        read.hidden = true;
      } finally {
        read.textContent = label;
        read.disabled = false;
      }
    }));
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

  // ── A new price, the utility statement, a defect ──
  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-price], [data-read-statement], [data-ready-reply], [data-remember]');
    if (!button) return;
    const { price, cents, readStatement, readyReply, kind, remember, title, done, none, busy } = button.dataset;
    run(button, async () => {
      if (price) {
        await ui.api(`/api/contracts/${Number(price)}`, { method: 'PATCH', body: { price_cents: Number(cents) } });
        location.reload();
      } else if (readyReply) {
        const draft = await ui.api(`/api/files/${Number(readyReply)}/ready-reply`, { method: 'POST', body: { kind } });
        location.assign(`/reply-drafts/${Number(draft.id)}`);
      } else if (remember) {
        await ui.api('/api/own-dates', { method: 'POST', body: { title: title.slice(0, 200), due_date: remember } });
        button.textContent = done;
      } else {
        const label = button.textContent;
        button.textContent = busy;
        try {
          const answer = await ui.api(`/api/files/${Number(readStatement)}/statement/read`, { method: 'POST' });
          if (answer.found) location.reload();
          else if (wrong) wrong.textContent = none;
        } finally {
          button.textContent = label;
        }
      }
    });
  });

  // ── Own dates and buttons ──
  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form.matches('[data-own-date]')) return;
    event.preventDefault();
    const body = Object.fromEntries(new FormData(form));
    run(form.querySelector('[type=submit]'), async () => {
      await ui.api('/api/own-dates', { method: 'POST', body });
      location.reload();
    });
  });

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-date], [data-remind], [data-cancel], [data-tip-close], [data-tips-off], [data-tips-on], [data-tip-go]');
    if (!button) return;
    const { date, remind, status, cancel } = button.dataset;
    const reload = () => location.reload();
    if (date) run(button, () => ui.api(`/api/own-dates/${Number(date)}`, { method: 'PATCH', body: { status } }).then(reload));
    else if (cancel) {
      run(button, async () => {
        const draft = await ui.api('/api/reply-drafts', { method: 'POST', body: { kind: 'cancellation', contract_id: Number(cancel) } });
        location.assign(`/reply-drafts/${Number(draft.id)}`);
      });
    } else if ('remind' in button.dataset) {
      const { year } = document.getElementById('first-tax').dataset;
      run(button, () => ui.api(`/api/first-tax/${Number(year)}`, { method: 'PUT', body: { kind: remind || null } }).then(reload));
    } else if ('tipsOn' in button.dataset) run(button, () => ui.api('/api/tips', { method: 'PUT', body: { on: true } }).then(reload));
    else {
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
