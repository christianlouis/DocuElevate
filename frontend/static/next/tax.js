// One tax year of the new interface (#1861): questions, correcting a group, and the folder for the tax adviser.
// An answer is sent when the time to take it back is over (ui.later in app.js), because a confirmed receipt may go to
// the receipt inbox of the bookkeeping by mail.
(function () {
  'use strict';

  const { ui } = window;
  const { year, person, questions, categories, text, reviewing } = JSON.parse(document.getElementById('tax-data').textContent);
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
    learn(JSON.parse(fresh.getElementById('tax-data').textContent));
    const open = new Set([...document.querySelectorAll('[data-group][open]')].map((one) => one.dataset.group));
    document.querySelectorAll('[data-fresh]').forEach((part) => {
      const next = fresh.querySelector(`[data-fresh="${part.dataset.fresh}"]`);
      if (!next) return;
      next.querySelectorAll('[data-group]').forEach((one) => { one.open = open.has(one.dataset.group); });
      const focused = part.contains(document.activeElement) && document.activeElement;
      part.replaceWith(document.adoptNode(next));
      if (!focused) return;
      const group = focused.closest('[data-group]')?.dataset.group;
      (next.querySelector(`[data-group="${CSS.escape(group || '')}"] summary`) || next.querySelector('summary') || by('tax').querySelector('h1')).focus();
    });
  }

  // ── Learning from the answers ──
  // The server looks at the open suggestions again after every answer, and with AI after every ten.
  let resting = false; // between two blocks no question is on the screen
  let watching = false;

  /** Take over the newest suggestions. The question on the screen does not change under the person's hands. */
  function learn(fresh) {
    const newest = new Map(fresh.questions.map((one) => [one.id, one]));
    questions.forEach((one, index) => {
      if (index || resting) Object.assign(one, newest.get(one.id));
    });
    if (fresh.reviewing) watchReview();
  }

  /** Say that the AI is looking at the other letters, and take over what it found. */
  async function watchReview() {
    if (watching) return;
    watching = true;
    by('reviewing').textContent = text.reviewing;
    const query = new URLSearchParams({ year, person });
    try {
      for (let wait = 2000, turns = 0; turns < 40; turns += 1, wait = Math.min(wait * 1.3, 10000)) {
        await new Promise((resolve) => { setTimeout(resolve, wait); });
        if (!(await ui.api(`/api/tax-folder/review?${query}`)).running) break;
      }
    } catch { /* the suggestions stay as they are */ }
    by('reviewing').textContent = '';
    watching = false;
    refresh();
  }

  document.addEventListener('round:end', () => { resting = true; });

  /**
   * Put an entry into a group, or out of the tax return when `category` is empty. `place` is another tax return or
   * property the person chose for it.
   */
  function settle(item, category, before, redo, after, place) {
    const values = { title: item.title, category: categories[category] };
    ui.later(fill(category ? text.saidIn : text.saidOut, values), {
      path: `/api/tax-items/${encodeURIComponent(item.id)}`,
      method: 'PATCH',
      body: { ...(category ? { status: 'confirmed', category } : { status: 'rejected' }), ...(place ? { place } : {}) },
      done: () => { refresh(); after?.(); },
      back: (error) => {
        if (error?.status === 404) return true; // the letter is gone
        redo();
        if (error) ui.notice(document.body.dataset.error);
        return false;
      },
    });
    before();
  }

  // ── One question at a time, ten in a block ──
  const block = ui.block(`tax:${year}:${person}`);

  /** Tell others that a block is done and that its answers have arrived ("round:end"). */
  function ended() {
    if (!block.state(questions.length).left) document.dispatchEvent(new CustomEvent('round:end', { detail: { year, person } }));
  }

  const named = (category, label) => [categories[category], label].filter(Boolean).join(' · ');

  function draw(focus) {
    const now = block.show(by('check-progress'), questions.length);
    const question = now.left ? questions[0] : null;
    by('check').hidden = !question;
    by('check-done').hidden = Boolean(question) || !now.size;
    if (!question) {
      by('check-next').hidden = !now.following;
      by('check-next').textContent = now.following === 1 ? text.nextOne : fill(text.next, { count: now.following });
      if (focus) by('check-done').querySelector('strong').focus();
      return;
    }
    by('check-letter').href = `/files/${encodeURIComponent(question.file)}`;
    by('check-title').textContent = question.title;
    by('check-about').textContent = question.about;
    resting = false;
    by('check').querySelector('.check').hidden = false;
    by('alike').hidden = true;
    by('check-question').textContent = question.out ? text.questionOut
      : fill(text.question, { category: named(question.category, question.label) });
    by('check-why').textContent = question.why;
    by('check-why').hidden = !question.why;
    by('check-all').hidden = now.left < 2;
    by('check-all').textContent = fill(text.all, { count: now.left });
    if (focus) by('check').querySelector('h2').focus();
  }

  function answer(question, category, place) {
    settle(question, category, () => {
      questions.splice(questions.indexOf(question), 1);
      block.add(1);
      if (place || !offer(question, category)) draw(true);
    }, () => {
      questions.unshift(question);
      block.add(-1);
      draw(true);
    }, ended, place);
  }

  /** Accept what is left of the block as it is shown, all together: when it does not arrive, all of it stays open. */
  async function acceptBlock() {
    await ui.settled();
    const rest = questions.slice(0, block.state(questions.length).left);
    if (!rest.length) return;
    const answers = rest.map((one) => ({ id: one.id, category: one.out ? null : one.category }));
    await ui.api('/api/tax-items/answers', { method: 'POST', body: { answers } });
    questions.splice(0, rest.length);
    block.add(rest.length);
  }

  // ── The same answer for letters of one kind from one sender ──
  const declined = new Set();
  let offered = null;

  /** Ask once whether the other letters like this one get the same answer. */
  function offer(question, category) {
    const key = `${question.similar} ${category}`;
    // "No" was said to one group, so it is only offered for letters that are suggested for the same one.
    const alike = questions.filter((one) => question.similar && one.similar === question.similar
      && (category || one.category === question.category)).slice(0, 20);
    if (!alike.length || declined.has(key)) return false;
    offered = { alike, category, key };
    const values = { count: alike.length, sender: question.sender, category: categories[category] };
    by('alike-title').textContent = fill(alike.length === 1 ? text.alikeOne : text.alikeMany, values);
    by('alike-question').textContent = fill(category ? text.alikeIn : text.alikeOut, values);
    by('alike-list').replaceChildren(...alike.map((one) => {
      const line = document.createElement('li');
      const label = document.createElement('label');
      const box = Object.assign(document.createElement('input'), { type: 'checkbox', checked: true, value: one.id });
      const info = Object.assign(document.createElement('span'), { className: 'info' });
      info.append(Object.assign(document.createElement('strong'), { textContent: one.title }),
        Object.assign(document.createElement('span'), { textContent: one.about }));
      label.append(box, info);
      // In a new tab, because this answer is still open.
      const link = Object.assign(document.createElement('a'), {
        href: `/files/${encodeURIComponent(one.file)}`, target: '_blank', rel: 'noopener', textContent: text.look,
      });
      link.setAttribute('aria-label', fill(text.lookLabel, { title: one.title }));
      line.append(label, link);
      return line;
    }));
    countAlike();
    block.show(by('check-progress'), questions.length);
    by('check').hidden = false;
    by('check').querySelector('.check').hidden = true;
    by('alike').hidden = false;
    by('alike-title').focus();
    return true;
  }

  const ticked = () => [...by('alike-list').querySelectorAll('input:checked')].map((box) => Number(box.value));

  function countAlike() {
    const count = ticked().length;
    by('alike-yes').disabled = !count;
    by('alike-yes').textContent = fill(count === 1 ? text.alikeYesOne : text.alikeYesMany, { count });
  }

  by('alike').addEventListener('change', countAlike);
  by('alike').addEventListener('submit', (event) => {
    event.preventDefault();
    const { alike, category, key } = offered;
    const ids = new Set(ticked());
    const chosen = alike.filter((one) => ids.has(one.id));
    if (chosen.length < alike.length) declined.add(key);
    ui.later(fill(chosen.length === 1 ? text.saidAlikeOne : text.saidAlikeMany, { count: chosen.length }), {
      path: '/api/tax-items/answers',
      body: { answers: chosen.map((one) => ({ id: one.id, category: category || null })) },
      done: () => { refresh(); ended(); },
      back: (error) => {
        if (error?.status === 404) return true; // one of the letters is gone
        questions.unshift(...chosen);
        block.add(-chosen.length);
        draw(true);
        if (error) ui.notice(document.body.dataset.error);
        return false;
      },
    });
    chosen.forEach((one) => questions.splice(questions.indexOf(one), 1));
    block.add(chosen.length);
    draw(true);
  });
  by('alike-no').addEventListener('click', () => {
    declined.add(offered.key);
    draw(true);
  });

  // ── Another group ──
  let choosing = null;

  function choose(item, chosen) {
    choosing = chosen;
    by('where-list').querySelectorAll('button').forEach((one) => {
      one.setAttribute('aria-pressed', String(one.dataset.category === item.category));
    });
    if (by('where-place')) {
      const known = Boolean(item.place); // somebody else's letter stays where its owner put it
      by('where-place').hidden = !known;
      document.querySelector('[for="where-place"]').hidden = !known;
      by('where-hint').hidden = !known;
      by('where-place').value = item.place;
      by('where-place').dataset.was = item.place;
    }
    ui.open('where');
  }

  /** The place chosen in the dialog, or nothing when it stayed the same. */
  function chosenPlace() {
    const field = by('where-place');
    return field && !field.hidden && field.value !== field.dataset.was ? field.value : undefined;
  }

  function change(button) {
    const item = { id: button.dataset.change, title: button.dataset.title, category: button.dataset.category, place: button.dataset.place };
    const line = button.closest('li');
    choose(item, (category, place) => {
      const open = questions.find((one) => String(one.id) === item.id);
      if (open) {
        answer(open, category, place);
        return;
      }
      settle(item, category, () => { line.hidden = true; by('tax').querySelector('summary')?.focus(); }, () => { line.hidden = false; }, undefined, place);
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
      const { answer: said } = button.dataset;
      // "No" to "leave it out?" means that it belongs somewhere, so the person says where.
      if (said === 'other' || (question.out && said === 'no')) choose(question, (category, place) => answer(question, category, place));
      else answer(question, said === 'yes' && !question.out ? question.category : '');
    } else if ('change' in button.dataset) {
      change(button);
    } else if (button.closest('#where-list')) {
      const place = chosenPlace();
      by('where').close();
      choosing(button.dataset.category, place);
    } else if (button.id === 'check-all') {
      by('all-title').textContent = fill(text.allTitle, { count: block.state(questions.length).left });
      ui.open('all');
    } else if (button.id === 'all-yes') {
      button.disabled = true;
      try {
        await acceptBlock();
      } catch {
        ui.notice(document.body.dataset.error);
      }
      by('all').close();
      button.disabled = false;
      draw(true);
      await refresh();
      ended();
    } else if (button.id === 'check-next') {
      button.disabled = true;
      await ui.settled();
      button.disabled = false;
      if (block.state(questions.length).left) return; // the last answer did not arrive and is a question again
      block.restart();
      draw(true);
    }
  });

  draw(false);
  if (reviewing) watchReview();
})();
