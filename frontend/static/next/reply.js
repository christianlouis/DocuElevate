// Own letters (#1943): start a draft, change it, and file it. Every change is saved at once; the server writes the text.
(function () {
  'use strict';

  const { ui } = window;
  const data = document.getElementById('reply-data')?.dataset;
  const path = data && `/api/reply-drafts/${Number(data.draft)}`;
  let busy = false;

  /** Run one step at a time. A refusal of the server carries a text for the person. */
  async function run(step) {
    if (busy) return;
    busy = true;
    try {
      await step();
    } catch (error) {
      const text = error.status === 409 && typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
      const place = document.getElementById('reply-wrong');
      if (place && !document.querySelector('dialog[open]')) place.textContent = text;
      else ui.notice(text);
    } finally {
      busy = false;
    }
  }

  async function refresh() {
    const response = await fetch(location.href, { credentials: 'same-origin' });
    if (!response.ok) throw new Error('refresh');
    const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
    document.querySelectorAll('[data-fresh]').forEach((part) => {
      const other = fresh.getElementById(part.id);
      if (other) part.replaceChildren(...other.childNodes);
    });
    document.title = fresh.title;
  }

  const save = (body) => run(async () => {
    await ui.api(path, { method: 'PATCH', body });
    document.querySelector('dialog[open]')?.close();
    await refresh();
    ui.notice(data.saved);
  });

  document.addEventListener('submit', (event) => {
    const { save: part } = event.target.dataset;
    const waits = 'wait' in event.target.dataset;
    if (!part && !waits) return;
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.target));
    if (part) {
      save(['recipient', 'sender'].includes(part) ? { [part]: values } : values);
      return;
    }
    run(async () => {
      await ui.api(`/api/files/${Number(data.filed)}/matter/wait`, { method: 'POST', body: values });
      location.reload();
    });
  });

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-write], [data-set], [data-file-draft], [data-discard]');
    if (!button) return;
    const { write, file, set } = button.dataset;
    if (write) {
      run(async () => {
        const draft = await ui.api('/api/reply-drafts', { method: 'POST', body: { kind: write, file_id: Number(file) } });
        location.assign(`/reply-drafts/${Number(draft.id)}`);
      });
    } else if (set) save(JSON.parse(set));
    else if ('discard' in button.dataset) {
      run(async () => {
        await ui.api(path, { method: 'DELETE' });
        location.assign(data.back);
      });
    } else {
      run(async () => {
        await ui.api(`${path}/file`, { method: 'POST' });
        location.reload();
      });
    }
  });
})();
