// Letters that could not be read or filed (#1862). Trying again starts at once and the line goes away. Leaving a letter
// is sent when the time to take it back is over; see ui.later() in app.js.
(function () {
  'use strict';

  const page = document.getElementById('failed');
  const { ui } = window;
  const by = (id) => document.getElementById(id);
  const sorry = () => ui.notice(document.body.dataset.error);
  const idOf = (line) => Number(line.dataset.letter);
  const numbers = (list) => (list ? list.split(',').map(Number) : []);
  const groupOf = (line) => line.closest('section');
  const gone = new Set(); // lines that are settled; a line of "Show all" is hidden but not settled

  function say(kind, values) {
    return page.dataset[`said${kind[0].toUpperCase()}${kind.slice(1)}`]
      .replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  }

  const open = (group) => [...group.querySelectorAll('li')].filter((line) => !gone.has(line));

  /** Take lines away, or put them back, and keep the group and the empty page in step. */
  function show(lines, visible) {
    const group = groupOf(lines[0]);
    lines.forEach((line) => {
      if (visible) gone.delete(line);
      else gone.add(line);
      line.hidden = !visible;
    });
    const left = open(group);
    // The next one moves up when a group shows only a part.
    if (left.length && left.every((line) => line.hidden)) left.slice(0, lines.length).forEach((line) => { line.hidden = false; });
    group.hidden = !left.length;
    const more = group.querySelector('[data-more]');
    if (more) more.hidden = !left.some((line) => line.hidden);
    group.querySelectorAll('[data-all], [data-leave-all]').forEach((one) => { one.hidden = left.length < 2; });
    by('nothing').hidden = Boolean(page.querySelector('section:not([hidden])'));
    if (visible) return;
    const next = left.find((line) => !line.hidden) || page.querySelector('section:not([hidden]) li:not([hidden])');
    (next ? next.querySelector('a') : page.querySelector('h1')).focus();
  }

  // ── Trying again ──
  /** Ask the server for these letters and return the ids that it has taken. */
  async function start(kind, ids, group) {
    if (kind === 'read') {
      if (ids.length === 1) {
        await ui.api(`/api/files/${ids[0]}/reprocess`, { method: 'POST' });
        return ids;
      }
      const done = await ui.api('/api/files/bulk-reprocess', { method: 'POST', body: { file_ids: ids, step_up: false } });
      return (done.processed_files || []).map((one) => one.file_id);
    }
    const { destination } = group.dataset;
    const done = await ui.api('/api/files/bulk-redeliver', { method: 'POST', body: { destination, file_ids: ids } });
    return done.queued.filter((one) => one.destination === destination).map((one) => one.file_id);
  }

  async function again(button, kind, lines) {
    const group = groupOf(button);
    button.disabled = true;
    try {
      const taken = new Set(await start(kind, lines.map(idOf), group));
      const done = lines.filter((line) => taken.has(idOf(line)));
      if (done.length) show(done, false);
      const failed = lines.length - done.length;
      if (failed) ui.notice(say('some', { count: failed }));
      else if (lines.length === 1) ui.notice(say(kind, { title: lines[0].dataset.title }));
      else ui.notice(say('all', { count: done.length }));
    } catch {
      sorry();
    } finally {
      button.disabled = false;
    }
  }

  // ── Leaving it ──
  function leave(lines, kind) {
    const [line] = lines;
    const ids = lines.flatMap((one) => [idOf(one), ...numbers(one.dataset.copies)]);
    const said = lines.length === 1 ? say(kind, { title: line.dataset.title }) : say(`${kind}All`, { count: lines.length });
    ui.later(said, {
      path: kind === 'trash' ? '/api/files/bulk-delete' : '/api/files/skip-delivery',
      body: kind === 'trash' ? ids : { destination: groupOf(line).dataset.destination, file_ids: ids },
      back: (error) => {
        if (error?.status === 404) return true; // the letter is gone already
        show(lines, true);
        if (error) sorry();
        else line.querySelector('a').focus();
        return false;
      },
    });
    show(lines, false);
  }

  // ── Password ──
  let locked = null;
  const form = by('password-form');

  function askPassword(line) {
    locked = line;
    form.reset();
    by('password-error').textContent = '';
    by('password-letter').textContent = line.dataset.title;
    const others = open(groupOf(line)).length - 1;
    by('password-others').hidden = !others;
    by('password-others-text').textContent = form.dataset.others.replace('{count}', others);
    ui.open('password');
    form.elements.password.focus();
  }

  async function unlock(choice, wrong) {
    const lines = form.elements.others.checked
      ? [locked, ...open(groupOf(locked)).filter((line) => line !== locked)].slice(0, 200) // the limit of the server
      : [locked];
    const buttons = form.querySelectorAll('button');
    buttons.forEach((one) => { one.disabled = true; });
    by('password-error').textContent = '';
    try {
      const done = await ui.api('/api/files/unlock-batch', { method: 'POST', body: { ...choice, file_ids: lines.map(idOf) } });
      const opened = lines.filter((line) => done.unlocked.includes(idOf(line)));
      if (!opened.length) {
        by('password-error').textContent = done.wrong_password.length ? wrong : document.body.dataset.error;
        return;
      }
      by('password').close();
      show(opened, false);
      ui.notice(opened.length === 1 ? say('read', { title: opened[0].dataset.title }) : say('all', { count: opened.length }));
    } catch (error) {
      by('password-error').textContent = error.status === 429 ? form.dataset.busy : document.body.dataset.error;
    } finally {
      buttons.forEach((one) => { one.disabled = false; });
    }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const { value } = form.elements.password;
    form.elements.password.value = ''; // not kept longer than needed
    unlock({ password: value }, form.dataset.wrong);
  });
  by('password-saved')?.addEventListener('click', () => unlock({ try_saved: true }, form.dataset.none));

  // ── Another way to a storage that takes only small files ──
  let tooBig = null;

  async function askWay(line) {
    const { destination } = groupOf(line).dataset;
    let modes = [];
    try {
      const query = new URLSearchParams({ destination });
      ({ modes } = await ui.api(`/api/files/${idOf(line)}/delivery-options?${query}`));
    } catch (error) {
      if (error.status !== 400) { // 400: this storage offers no other way
        sorry();
        return;
      }
    }
    tooBig = line;
    const buttons = [...by('options-list').querySelectorAll('button')];
    buttons.forEach((one) => { one.hidden = !modes.includes(one.dataset.mode); });
    by('options-none').hidden = buttons.some((one) => !one.hidden);
    ui.open('options');
  }

  async function send(mode) {
    const line = tooBig;
    by('options').close();
    try {
      await ui.api(`/api/files/${idOf(line)}/redeliver`, {
        method: 'POST', body: { destination: groupOf(line).dataset.destination, mode },
      });
      show([line], false);
      ui.notice(say('file', { title: line.dataset.title }));
    } catch {
      sorry();
    }
  }

  document.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    const line = button.closest('[data-letter]');
    const { all, leave: kind, leaveAll, mode } = button.dataset;
    if (mode) send(mode);
    else if (leaveAll) leave(open(groupOf(button)), leaveAll);
    else if (kind) leave([line], kind);
    else if (button.dataset.do === 'password') askPassword(line);
    else if (button.dataset.do === 'options') askWay(line);
    else if (button.dataset.do) again(button, button.dataset.do, [line]);
    else if (all) {
      const together = new Set(numbers(groupOf(button).dataset.together));
      again(button, all, open(groupOf(button)).filter((one) => together.has(idOf(one))));
    } else if ('more' in button.dataset) {
      const hidden = open(groupOf(button)).filter((one) => one.hidden);
      hidden.forEach((one) => { one.hidden = false; });
      button.hidden = true;
      hidden[0].querySelector('a').focus();
    }
  });
})();
