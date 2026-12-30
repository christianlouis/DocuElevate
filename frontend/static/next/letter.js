// Page of one letter in the new interface (#1757). A correction is saved at once and can be taken back. Giving the
// letter to somebody and filing it again reach into a storage, so they are sent once the time to take them back is over.
(function () {
  'use strict';

  const data = JSON.parse(document.getElementById('letter-data').textContent);
  const { receivers, text } = data;
  const file = Number(data.file);
  const pages = Number(data.pages);
  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  const metadata = { title: 'title', sender: 'absender', amount: 'betrag', date: 'date', place: 'bereich' };

  // ── The paper ──────────────────────────────────────────────────────────
  const paper = document.getElementById('letter-paper');
  let page = 1;

  function leaf(step) {
    page = Math.min(Math.max(page + step, 1), pages);
    paper.querySelector('.paper').classList.remove('missing');
    paper.querySelector('img').src = `/api/files/${file}/pages/${page}/thumbnail?width=900`;
    document.getElementById('letter-page').textContent = fill(text.counter, { n: page, pages });
    document.querySelector('[data-leaf="-1"]').disabled = page === 1;
    document.querySelector('[data-leaf="1"]').disabled = page === pages;
  }
  paper.addEventListener('click', () => window.ui.view(file, page, pages));

  // Back to where the person came from. The search, the person and the page of a list stand in its address.
  try {
    const from = new URL(document.referrer);
    if (from.origin === location.origin && from.pathname !== location.pathname) {
      const back = document.getElementById('letter-back');
      back.href = from.pathname + from.search;
      if (from.pathname !== '/files') {
        const questions = ['/attention/cards', '/attention/ask'].includes(from.pathname);
        back.querySelector('span').textContent = questions ? back.dataset.questions : back.dataset.page;
      }
    }
  } catch { /* opened from outside: the link leads to all letters */ }

  /** The server writes the time of the time stamp in UTC; only the browser knows the reader's time zone. */
  function showLocalTimes() {
    document.querySelectorAll('time[data-local-time]').forEach((element) => {
      const locale = document.documentElement.lang || undefined;
      element.textContent = new Date(element.dateTime).toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'medium' });
    });
  }
  showLocalTimes();

  // ── Saving ─────────────────────────────────────────────────────────────
  /** Take the parts that show the letter from the server, which knows how to write amounts and dates. */
  async function refresh() {
    const focused = document.activeElement?.closest?.('[data-field]')?.dataset.field;
    const response = await fetch(location.href, { credentials: 'same-origin' });
    const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
    if (!response.ok || !fresh.getElementById('letter-facts')) {
      location.assign('/files'); // the letter is not ours to read any more
      return;
    }
    document.querySelectorAll('[data-fresh]').forEach((part) => {
      const other = fresh.getElementById(part.id);
      if (other) part.replaceChildren(...other.childNodes);
    });
    document.title = fresh.title;
    showLocalTimes();
    if (focused) document.querySelector(`[data-field="${focused}"]`)?.focus();
  }

  function patch(field, value, fact) {
    if (field === 'due') return window.ui.api(`/api/facts/${fact}`, { method: 'PATCH', body: { due_date: value || null } });
    return window.ui.api(`/api/files/${file}/metadata`, { method: 'PATCH', body: { [metadata[field]]: value } });
  }

  async function save(button, value) {
    const { field, stored, fact } = button.dataset;
    await patch(field, value, fact);
    await refresh();
    window.ui.notice(text.saved, {
      undo: async () => {
        await patch(field, stored, fact);
        await refresh();
      },
    });
  }

  /** Close an entry of "what is coming up" here at the letter. It leaves both lists at once and can be undone. */
  async function settle(button) {
    const { status } = button.dataset;
    const { task, label } = button.closest('[data-task]').dataset;
    const set = async (value) => {
      await window.ui.api(`/api/facts/${encodeURIComponent(task)}`, { method: 'PATCH', body: { status: value } });
      await refresh();
    };
    button.disabled = true;
    try {
      await set(status);
      (document.querySelector('.tasks button') || document.querySelector('.facts button'))?.focus();
      window.ui.notice(fill(status === 'done' ? text.taskDone : text.taskDismissed, { label }), {
        undo: () => set('open'),
      });
    } catch {
      button.disabled = false;
      window.ui.notice(document.body.dataset.error);
    }
  }

  // ── Steps that wait until nobody takes them back ───────────────────────
  let waiting = null;
  const sending = new Set();

  async function send(step, keepalive = false) {
    if (waiting === step) waiting = null;
    const running = window.ui.api(step.path, { method: step.method || 'POST', body: step.body, keepalive });
    sending.add(running);
    try {
      await running;
      if (!keepalive) await (step.done || refresh)();
    } catch (error) {
      step.back?.();
      window.ui.notice(error.status === 409 && step.conflict ? step.conflict : document.body.dataset.error);
      return false;
    } finally {
      sending.delete(running);
    }
    return true;
  }

  function later(message, step) {
    window.ui.notice(message, {
      undo: async () => { waiting = null; step.back?.(); },
      gone: () => { if (waiting === step) send(step); },
    });
    waiting = step;
  }

  // A link waits until the step has arrived, so that the next page already knows it.
  document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.target || (!waiting && !sending.size)) return;
    event.preventDefault();
    const step = waiting;
    if (step) {
      waiting = null;
      try {
        await window.ui.api(step.path, { method: step.method || 'POST', body: step.body });
      } catch {
        step.back?.();
        window.ui.notice(document.body.dataset.error);
        return;
      }
    }
    await Promise.allSettled([...sending]);
    location.assign(link.href);
  });
  window.addEventListener('pagehide', () => { if (waiting) send(waiting, true); });

  /** Ask how to delete the letter. Until that can no longer be taken back, the page shows it as if it was gone. */
  async function remove() {
    const choice = await window.askDelete([file]);
    if (!choice) return;
    const sheet = document.querySelector('.split');
    sheet.inert = true;
    later(choice.copies ? text.deletingAll : text.deleting, {
      path: `/api/files/${file}?copies=${choice.copies}`,
      method: 'DELETE',
      back: () => { sheet.inert = false; },
      done: () => location.assign(document.getElementById('letter-back').href),
    });
  }

  /** Show the person at once, and send *step* when the time to take it back is over. */
  function change(receiver, message, step) {
    document.getElementById('person').close();
    const shown = document.getElementById('letter-person');
    const before = [...shown.childNodes];
    const person = document.createElement('span');
    person.className = 'person';
    const avatar = document.createElement('span');
    avatar.className = 'avatar';
    avatar.dataset.color = receiver.color;
    avatar.setAttribute('aria-hidden', 'true');
    avatar.textContent = receiver.name.slice(0, 1).toUpperCase();
    const name = document.createElement('span');
    name.textContent = receiver.name;
    person.append(avatar, name);
    shown.replaceChildren(person);
    later(message, {
      ...step,
      back: () => document.getElementById('letter-person')?.replaceChildren(...before),
    });
  }

  const give = (receiver) => change(receiver, fill(text.giving, { name: receiver.name }), {
    path: '/api/files/owner-transfer',
    body: { file_ids: [file], user_id: receiver.id, tribe_id: receiver.tribe, visibility: receiver.visibility },
  });

  /** Give a person in the Tribe access to the letter, or take it back. Both are done at once and can be undone. */
  async function pass(button) {
    const { copy, name } = button.dataset;
    const had = button.getAttribute('aria-pressed') === 'true';
    const path = `/api/files/${file}/copies/${encodeURIComponent(copy)}`;
    button.disabled = true;
    try {
      await window.ui.api(path, { method: had ? 'DELETE' : 'PUT' });
      await refresh();
      document.querySelector(`[data-copy="${CSS.escape(copy)}"]`)?.focus();
      window.ui.notice(fill(had ? text.takenBack : text.given, { name }), {
        undo: async () => {
          await window.ui.api(path, { method: had ? 'PUT' : 'DELETE' });
          await refresh();
        },
      });
    } catch {
      button.disabled = false;
      window.ui.notice(document.body.dataset.error);
    }
  }

  // ── Dialogs ────────────────────────────────────────────────────────────
  const input = document.getElementById('edit-value');
  let edited = null;

  function edit(button) {
    const { field } = button.dataset;
    edited = button;
    document.getElementById('edit-title').textContent = text[field];
    document.getElementById('edit-hint').textContent = field === 'amount' ? text.amountHint : '';
    document.getElementById('edit-wrong').textContent = '';
    input.type = field === 'date' || field === 'due' ? 'date' : 'text';
    input.inputMode = field === 'amount' ? 'decimal' : '';
    input.value = button.dataset.edit;
    window.ui.open('edit');
    input.focus();
    if (input.type === 'text') input.select();
  }

  document.getElementById('edit-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const wrong = document.getElementById('edit-wrong');
    const button = event.target.querySelector('[type="submit"]');
    const value = input.value.trim();
    const { field } = edited.dataset;
    if (value === edited.dataset.edit) {
      document.getElementById('edit').close();
      return;
    }
    if ((field === 'title' && !value) || !input.checkValidity()) {
      wrong.textContent = text.wrong;
      input.focus();
      return;
    }
    button.disabled = true;
    wrong.textContent = '';
    try {
      const target = edited;
      await save({ dataset: { ...target.dataset } }, value);
      document.getElementById('edit').close();
      document.querySelector(`[data-field="${field}"]`)?.focus();
    } catch (error) {
      const invalid = error.status === 422;
      wrong.textContent = invalid ? (field === 'amount' ? text.wrongAmount : text.wrong) : document.body.dataset.error;
      input.focus();
    } finally {
      button.disabled = false;
    }
  });

  document.addEventListener('submit', async (event) => {
    if (event.target.id !== 'place-form') return;
    event.preventDefault();
    const button = document.querySelector('[data-field="place"]');
    const chosen = new FormData(event.target).get('topic');
    document.getElementById('place').close();
    if (!chosen || chosen === button.dataset.stored) return;
    try {
      await save({ dataset: { ...button.dataset } }, chosen);
    } catch {
      window.ui.notice(document.body.dataset.error);
    }
  });

  // ── The matter: the page of the matter shows the result, and there the letter can be taken out again ──
  async function putTogether(body) {
    try {
      const result = await window.ui.api(`/api/files/${file}/matter`, { method: 'PUT', body });
      location.assign(`/matters/${Number(result.matter.id)}`);
    } catch {
      window.ui.notice(document.body.dataset.error);
    }
  }
  document.addEventListener('letterpicked', (event) => putTogether({ with_file_id: event.detail.file_id }));
  document.querySelector('[data-matter]')?.addEventListener('click', (event) => {
    document.getElementById('letters').close();
    putTogether({ matter_id: Number(event.target.closest('[data-matter]').dataset.matter) });
  });

  document.addEventListener('click', (event) => {
    const control = event.target.closest('[data-leaf], [data-field], [data-receiver], [data-bring-back], [data-refile], [data-copy], [data-file-copy], [data-remove], [data-status]');
    if (!control) return;
    if ('remove' in control.dataset) remove();
    else if ('status' in control.dataset) settle(control);
    else if ('leaf' in control.dataset) leaf(Number(control.dataset.leaf));
    else if ('receiver' in control.dataset) give(receivers[Number(control.dataset.receiver)]);
    else if ('bringBack' in control.dataset) change(control.dataset, text.bringing, { path: `/api/files/${file}/bring-back` });
    else if ('copy' in control.dataset) pass(control);
    else if ('fileCopy' in control.dataset) {
      control.closest('dialog').close();
      const { fileCopy, name } = control.dataset;
      later(fill(text.filing, { name }), {
        path: `/api/files/${file}/copies/${encodeURIComponent(fileCopy)}/storage`,
        conflict: fill(text.noStorage, { name }),
      });
    } else if ('refile' in control.dataset) {
      control.closest('dialog')?.close();
      later(text.refiling, { path: `/api/files/${file}/refile`, conflict: text.noFile });
    } else if (['person', 'place', 'copy'].includes(control.dataset.field)) window.ui.open(control.dataset.field);
    else edit(control);
  });
})();
