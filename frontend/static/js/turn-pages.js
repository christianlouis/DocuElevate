// Turn the pages of a scan (components/turn_pages.html). The browser only shows the turned pages. The server turns them
// and runs the whole processing again.
(() => {
  const dialog = document.getElementById('turn-pages');
  if (!dialog) return;
  const part = name => dialog.querySelector(`[data-turn-${name}]`);
  const list = part('list');
  const save = part('save');
  const error = part('error');
  const url = `/api/files/${dialog.dataset.file}`;
  const INTERVAL = 5000;
  const BUDGET = 10 * 60 * 1000;
  let angles = {}; // page number: clockwise angle; it may pass 360, so the picture never spins back
  let saved = false;

  async function call(address, options = {}) {
    const headers = { 'Content-Type': 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]');
    if (token && token.content) headers['X-CSRF-Token'] = token.content;
    const response = await fetch(address, { cache: 'no-store', headers, ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : dialog.dataset.failed);
    return data;
  }

  const message = problem => (problem instanceof TypeError ? dialog.dataset.failed : problem.message);
  const chosen = () =>
    Object.fromEntries(
      Object.entries(angles)
        .map(([page, angle]) => [page, ((angle % 360) + 360) % 360])
        .filter(([, angle]) => angle),
    );

  function turn(page, angle) {
    angles[page] = (angles[page] || 0) + (angle === 270 ? -90 : angle);
    list.children[page - 1].querySelector('img')?.style.setProperty('transform', `rotate(${angles[page]}deg)`);
    save.disabled = !Object.keys(chosen()).length;
  }

  function show(pages) {
    const template = dialog.querySelector('template');
    list.classList.toggle('single', pages === 1);
    part('all').hidden = pages === 1;
    for (let page = 1; page <= pages; page++) {
      const item = template.content.cloneNode(true);
      const label = dialog.dataset.page.replace('{n}', page);
      const picture = item.querySelector('img');
      picture.alt = label;
      picture.addEventListener('error', () => picture.replaceWith(dialog.dataset.noPicture), { once: true });
      picture.src = `${url}/pages/${page}/thumbnail?width=${pages === 1 ? 900 : 400}`;
      item.querySelector('[data-turn-label]').textContent = label;
      item.querySelectorAll('button').forEach(button => {
        button.setAttribute('aria-label', `${label}: ${button.getAttribute('aria-label')}`);
        button.addEventListener('click', () => turn(page, Number(button.dataset.angle)));
      });
      list.append(item);
    }
  }

  async function open() {
    angles = {};
    list.replaceChildren();
    part('all').hidden = true;
    error.textContent = '';
    save.disabled = true;
    dialog.showModal();
    try {
      show((await call(`${url}/page-turns`)).pages);
    } catch (problem) {
      error.textContent = message(problem);
    }
  }

  function watch(taskId) {
    const end = Date.now() + BUDGET;
    let started = false;
    const poll = async () => {
      try {
        const data = await call(url);
        const state = data.processing_status.status;
        if (state === 'pending' || state === 'processing') started = true;
        else if (started || data.logs.some(log => log.task_id === taskId)) return window.location.reload();
      } catch {
        // A short loss of connection does not stop the processing.
      }
      if (Date.now() < end) setTimeout(poll, INTERVAL);
      else part('running').textContent = dialog.dataset.late;
    };
    setTimeout(poll, INTERVAL);
  }

  document.addEventListener('click', event => {
    if (event.target.closest('[data-turn-pages]')) open();
  });
  part('close').addEventListener('click', () => dialog.close());
  part('all').addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button) for (let page = 1; page <= list.children.length; page++) turn(page, Number(button.dataset.angle));
  });
  // The page behind the dialog is out of date once the processing has started.
  dialog.addEventListener('close', () => saved && window.location.reload());
  save.addEventListener('click', async () => {
    save.disabled = true;
    error.textContent = '';
    dialog.inert = true; // a click now would not be part of what is being sent
    try {
      const result = await call(`${url}/page-turns`, { method: 'POST', body: JSON.stringify({ turns: chosen() }) });
      saved = true;
      part('choose').hidden = save.hidden = true;
      part('running').hidden = false;
      watch(result.task_id);
    } catch (problem) {
      error.textContent = message(problem);
      save.disabled = false;
    } finally {
      dialog.inert = false;
      if (saved) part('running').focus();
    }
  });
})();
