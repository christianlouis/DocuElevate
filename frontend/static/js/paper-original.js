// Give the paper of a letter a number and say where it lies (components/paper_original.html).
(() => {
  const dialog = document.getElementById('paper-original');
  if (!dialog) return;
  const words = dialog.dataset;
  const form = dialog.querySelector('[data-paper-form]');
  const done = dialog.querySelector('[data-paper-done]');
  const error = dialog.querySelector('[data-paper-error]');
  const before = form.elements.number.value;
  let saved = false;

  async function call(method, body) {
    const headers = { 'Content-Type': 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]');
    if (token && token.content) headers['X-CSRF-Token'] = token.content;
    const options = { method, headers, body: body && JSON.stringify(body) };
    const response = await fetch(`/api/files/${encodeURIComponent(words.file)}/paper`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : words.failed);
    return data;
  }

  /** Run one request. While it runs, nothing in the dialog can be pressed twice. */
  async function run(step) {
    error.textContent = '';
    dialog.inert = true;
    try {
      await step();
    } catch (problem) {
      error.textContent = problem instanceof TypeError ? words.failed : problem.message;
    } finally {
      dialog.inert = false;
    }
  }

  // The page takes its parts from the server again after a correction, so the button may be a new one.
  document.addEventListener('click', (event) => {
    if (event.target.closest('[data-paper-open]')) dialog.showModal();
    else if (event.target.closest('[data-paper-close]')) dialog.close();
  });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const typed = form.elements.number.value.trim();
    if (typed && !(/^\d{1,6}$/.test(typed) && Number(typed))) {
      error.textContent = words.wrong;
      form.elements.number.focus();
      return;
    }
    await run(async () => {
      const body = { place: form.elements.place.value.trim() };
      if (typed) body.number = Number(typed);
      const paper = await call('PUT', body);
      saved = true;
      // Whoever typed the number or changed only the place has it on the paper already.
      if (typed || String(paper.number) === before) {
        dialog.close();
        return;
      }
      dialog.querySelector('[data-paper-number]').textContent = paper.number;
      form.hidden = true;
      done.hidden = false;
    });
    if (!done.hidden) done.focus();
  });

  dialog.querySelector('[data-paper-remove]')?.addEventListener('click', () => run(async () => {
    await call('DELETE');
    saved = true;
    dialog.close();
  }));

  dialog.addEventListener('close', () => { if (saved) window.location.reload(); });
})();
