// Search page of the new interface (#1757): search while somebody types. The server draws every result.
(function () {
  'use strict';

  const form = document.getElementById('find');
  const field = document.getElementById('search');
  let timer;
  let request;

  function pictures() {
    document.querySelectorAll('[data-picture-of]').forEach((paper) => {
      window.ui.picture(paper, `/api/files/${encodeURIComponent(paper.dataset.pictureOf)}/pages/1/thumbnail?width=120`);
    });
  }

  function address() {
    const query = new URLSearchParams([...new FormData(form)].filter(([, value]) => value.trim()));
    return query.size ? `${form.action}?${query}` : form.action;
  }

  async function search() {
    clearTimeout(timer);
    request?.abort();
    request = new AbortController();
    const { signal } = request;
    const results = document.getElementById('results');
    const target = address();
    results.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(target, { credentials: 'same-origin', signal });
      const answer = new DOMParser().parseFromString(await response.text(), 'text/html');
      const fresh = answer.getElementById('results');
      if (!response.ok || !fresh) throw new Error('No results in the answer');
      results.replaceChildren(...fresh.childNodes);
      results.removeAttribute('aria-busy');
      // The numbers on these buttons belong to the result. Whoever uses the keyboard stays on the chosen one.
      const shows = document.getElementById('shows');
      const focused = shows.contains(document.activeElement);
      shows.replaceChildren(...answer.getElementById('shows').childNodes);
      if (focused) shows.querySelector(':checked')?.focus();
      history.replaceState(null, '', target);
      pictures();
    } catch {
      if (signal.aborted) return; // a newer search is running
      results.removeAttribute('aria-busy');
      window.ui.notice(document.body.dataset.error);
    }
  }

  form.addEventListener('submit', (event) => { event.preventDefault(); search(); });
  field.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(search, 300);
  });
  form.addEventListener('change', (event) => { if (event.target !== field) search(); });
  document.addEventListener('click', (event) => {
    if (!event.target.closest('[data-reset]')) return;
    event.preventDefault();
    field.value = '';
    form.querySelectorAll('[type="radio"][value=""]').forEach((all) => { all.checked = true; });
    field.focus();
    search();
  });

  pictures();
})();
