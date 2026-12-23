// One tax year of the new interface (#1861): questions, correcting a group, and the folder for the tax adviser.
// An answer is sent when the time to take it back is over (ui.later in app.js), because a confirmed receipt may go to
// the receipt inbox of the bookkeeping by mail.
(function () {
  'use strict';

  const { ui } = window;
  const { year, person, questions, categories, text } = JSON.parse(document.getElementById('tax-data').textContent);
  const by = (id) => document.getElementById(id);
  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);

  /** Fetch the page again and take over the numbers and the lists; opened groups stay open. */
  async function refresh() {
    let fresh;
    try {
      const answer = await fetch(location.href, { credentials: 'same-origin' });
      if (!answer.ok) return;
      fresh = new DOMParser().parseFromString(await answer.text(), 'text/html');
    } catch {
      return; // the numbers are a little old, everything else works
    }
    const open = new Set([...document.querySelectorAll('[data-group][open]')].map((one) => one.dataset.group));
    document.querySelectorAll('[data-fresh]').forEach((part) => {
      const next = fresh.querySelector(`[data-fresh="${part.dataset.fresh}"]`);
      if (!next) return;
      next.querySelectorAll('[data-group]').forEach((one) => { one.open = open.has(one.dataset.group); });
      const focused = part.contains(document.activeElement) && document.activeElement;
      part.replaceWith(document.adoptNode(next));
      if (!focused) return;
      const group = focused.closest('[data-group]')?.dataset.group;
      (next.querySelector(`[data-group="${group}"] summary`) || next.querySelector('summary') || by('tax').querySelector('h1')).focus();
    });
  }

  /** Put an entry into a group, or out of the tax return when `category` is empty. */
  function settle(item, category, before, redo) {
    const values = { title: item.title, category: categories[category] };
    ui.later(fill(category ? text.saidIn : text.saidOut, values), {
      path: `/api/tax-items/${encodeURIComponent(item.id)}`,
      method: 'PATCH',
      body: category ? { status: 'confirmed', category } : { status: 'rejected' },
      done: refresh,
      back: (error) => {
        if (error?.status === 404) return true; // the letter is gone
        redo();
        if (error) ui.notice(document.body.dataset.error);
        return false;
      },
    });
    before();
  }

  // ── One question at a time ──
  function draw(focus) {
    const [question] = questions;
    by('check').hidden = !question;
    if (!question) return;
    by('check-letter').href = `/files/${encodeURIComponent(question.file)}`;
    by('check-title').textContent = question.title;
    by('check-about').textContent = question.about;
    by('check-question').textContent = fill(text.question, { category: categories[question.category] });
    const left = questions.length - 1;
    by('check-left').textContent = left ? fill(left === 1 ? text.leftOne : text.leftMany, { count: left }) : '';
    by('check-all').hidden = !left;
    by('check-all').textContent = fill(text.all, { count: questions.length });
    if (focus) by('check').querySelector('h2').focus();
  }

  function answer(question, category) {
    settle(question, category, () => {
      questions.splice(questions.indexOf(question), 1);
      draw(true);
    }, () => {
      questions.unshift(question);
      draw(true);
    });
  }

  // ── Another group ──
  let choosing = null;

  function choose(item, chosen) {
    choosing = chosen;
    by('where-list').querySelectorAll('button').forEach((one) => {
      one.setAttribute('aria-pressed', String(one.dataset.category === item.category));
    });
    ui.open('where');
  }

  function change(button) {
    const item = { id: button.dataset.change, title: button.dataset.title, category: button.dataset.category };
    const line = button.closest('li');
    choose(item, (category) => {
      const open = questions.find((one) => String(one.id) === item.id);
      if (open) {
        answer(open, category);
        return;
      }
      settle(item, category, () => { line.hidden = true; by('tax').querySelector('summary')?.focus(); }, () => { line.hidden = false; });
    });
  }

  // ── The folder for the tax adviser ──
  let folder = null;

  function state(message) { by('handover-state').textContent = message; }

  async function watch(id) {
    for (let wait = 1500; ; wait = Math.min(wait * 1.3, 10000)) {
      await new Promise((resolve) => { setTimeout(resolve, wait); });
      const now = await ui.api(`/api/tax-folder/exports/${encodeURIComponent(id)}`);
      if (now.status !== 'pending') return now;
    }
  }

  by('handover-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.target;
    const button = form.querySelector('[type="submit"]');
    button.disabled = true;
    by('handover-ready').hidden = true;
    by('handover-share').hidden = true;
    state(text.making);
    try {
      const started = await ui.api('/api/tax-folder/exports', {
        method: 'POST', body: { year, person, include_unchecked: form.elements.unchecked.checked },
      });
      folder = await watch(started.id);
      if (folder.status !== 'ready') throw new Error(folder.status);
      by('handover-get').href = `/api/tax-folder/exports/${encodeURIComponent(folder.id)}/download`;
      by('handover-ready').hidden = false;
      state(text.made);
    } catch {
      state(text.failed);
    } finally {
      button.disabled = false;
    }
  });

  by('handover-link').addEventListener('click', async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const { url } = await ui.api(`/api/tax-folder/exports/${encodeURIComponent(folder.id)}/share`, {
        method: 'POST', body: { hours: 24 },
      });
      by('handover-share').hidden = false;
      by('handover-share').querySelector('input').value = url;
    } catch {
      state(document.body.dataset.error);
    } finally {
      button.disabled = false;
    }
  });

  by('handover-copy').addEventListener('click', async () => {
    const field = by('handover-share').querySelector('input');
    field.select();
    try {
      await navigator.clipboard.writeText(field.value);
      state(text.copied);
    } catch { /* clipboard blocked: the link is selected */ }
  });

  // ── Clicks ──
  document.addEventListener('click', async (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    if ('answer' in button.dataset) {
      const [question] = questions;
      if (button.dataset.answer === 'other') choose(question, (category) => answer(question, category));
      else answer(question, button.dataset.answer === 'yes' ? question.category : '');
    } else if ('change' in button.dataset) {
      change(button);
    } else if (button.closest('#where-list')) {
      by('where').close();
      choosing(button.dataset.category);
    } else if (button.id === 'check-all') {
      by('all-title').textContent = fill(text.allTitle, { count: questions.length });
      ui.open('all');
    } else if (button.id === 'all-yes') {
      button.disabled = true;
      try {
        await ui.api('/api/tax-folder/bulk-confirm', { method: 'POST', body: { year, person } });
        location.reload();
      } catch {
        by('all').close();
        ui.notice(document.body.dataset.error);
        button.disabled = false;
      }
    }
  });

  draw(false);
})();
