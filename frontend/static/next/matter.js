// Page of one matter in the new interface (#1937). Name and state are saved at once and can be undone. Moving letters and
// merging matters are sent once the time to take them back is over, because a merge cannot be taken apart again.
(function () {
  'use strict';

  const { ui } = window;
  const { matter, text } = JSON.parse(document.getElementById('matter-data').textContent);
  const path = `/api/matters/${Number(matter)}`;
  const place = (file) => `/api/files/${Number(file)}/matter`;
  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  const wrong = () => ui.notice(document.body.dataset.error);
  const close = (id) => document.getElementById(id).close();
  let moving = null;

  /** Take the parts that show the matter from the server, which knows dates, amounts and the next step. */
  async function refresh() {
    const response = await fetch(location.href, { credentials: 'same-origin' });
    if (!response.ok) {
      location.assign('/matters'); // its last letter has left
      return;
    }
    const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
    document.querySelectorAll('[data-fresh]').forEach((part) => {
      const other = fresh.getElementById(part.id);
      if (other) part.replaceChildren(...other.childNodes);
    });
    document.title = fresh.title;
  }

  async function change(body, before) {
    try {
      await ui.api(path, { method: 'PATCH', body });
      await refresh();
      ui.notice(text.saved, {
        undo: async () => {
          await ui.api(path, { method: 'PATCH', body: before });
          await refresh();
        },
      });
    } catch {
      wrong();
    }
  }

  function stateNow() {
    const { state, until } = document.getElementById('matter-state').dataset;
    return state === 'waiting' ? { state, waiting_until: until } : { state };
  }

  function later(message, step) {
    ui.later(message, {
      method: 'PUT',
      ...step,
      back: (error) => {
        step.back();
        if (error) wrong();
      },
      done: refresh,
    });
  }

  function take(target, name) {
    const line = moving;
    close('move');
    line.hidden = true;
    const { letter, title } = line.dataset;
    later(target ? fill(text.moved, { title, matter: name }) : fill(text.out, { title }), {
      path: place(letter),
      body: target ? { matter_id: Number(target) } : {},
      back: () => { line.hidden = false; },
    });
  }

  function add(letter) {
    const line = document.createElement('li');
    line.className = 'coming';
    line.textContent = letter.title;
    document.querySelector('.timeline').append(line);
    later(fill(text.added, { title: letter.title }), {
      path: place(letter.file_id),
      body: { matter_id: Number(matter) },
      back: () => line.remove(),
    });
  }

  function merge(file, name) {
    close('merge');
    const own = document.querySelector('.timeline [data-letter]:not([hidden])');
    if (!own) return;
    // Their letter joins one of ours, so this matter keeps its name and address.
    later(fill(text.merged, { matter: name }), {
      path: place(file),
      body: { with_file_id: Number(own.dataset.letter) },
      back: () => {},
    });
  }

  document.addEventListener('letterpicked', (event) => add(event.detail));
  document.getElementById('name-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const title = document.getElementById('name-value').value.trim();
    const before = document.getElementById('matter-state').dataset.title;
    close('name');
    if (title && title !== before) change({ title }, { title: before });
  });
  document.getElementById('wait-form').addEventListener('submit', (event) => {
    event.preventDefault();
    close('wait');
    change({ state: 'waiting', waiting_until: document.getElementById('wait-until').value }, stateNow());
  });
  document.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-state], [data-move], [data-target], [data-merge]');
    if (!button) return;
    const { state, target, name } = button.dataset;
    if (state) change({ state }, stateNow());
    else if ('move' in button.dataset) {
      moving = button.closest('[data-letter]');
      ui.open('move');
    } else if (target !== undefined) take(target, name);
    else merge(button.dataset.merge, name);
  });
})();
