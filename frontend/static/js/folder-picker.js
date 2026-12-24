// Folder picker for connected Dropbox, Google Drive and OneDrive accounts (#1040).
// The server browses with the stored sign-in; this page never sees a token. Folder names are untrusted text.
(function () {
  'use strict';

  const root = document.getElementById('folder-picker');
  if (!root) return;
  const texts = window.folderPickerTexts;
  const base = `/api/integrations/${encodeURIComponent(root.dataset.integrationId)}`;
  const el = (id) => document.getElementById(`folder-${id}`);
  const SIGN_IN_CODES = ['not_connected', 'expired', 'denied'];

  let current = null;
  let wanted = null;
  let latest = 0;

  async function api(path, options) {
    let response;
    try {
      response = await fetch(base + path, options);
    } catch (error) {
      throw { message: texts.unknown };
    }
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    const detail = data.detail;
    if (detail && typeof detail === 'object' && detail.message) throw detail;
    throw { message: typeof detail === 'string' ? detail : texts.unknown };
  }

  function send(method, body) {
    return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  }

  function showProblem(problem) {
    el('problem-text').textContent = problem.message;
    el('sign-in-box').classList.toggle('hidden', !SIGN_IN_CODES.includes(problem.code));
    // Without a first list there is nothing to go on with but trying again.
    el('retry-box').classList.toggle('hidden', current !== null || SIGN_IN_CODES.includes(problem.code));
    el('problem').classList.remove('hidden');
    el('browser').classList.toggle('hidden', current === null);
  }

  function folderButton(name, ref, className) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className;
    button.style.minHeight = '44px';
    button.textContent = name;
    button.addEventListener('click', () => open(ref));
    return button;
  }

  function renderTrail(trail) {
    const steps = [{ ref: '', name: texts.top }, ...trail];
    el('trail').replaceChildren(...steps.map((step, index) => {
      const item = document.createElement('li');
      item.className = 'flex items-center gap-1';
      if (index > 0) {
        const slash = document.createElement('span');
        slash.setAttribute('aria-hidden', 'true');
        slash.className = 'text-gray-400';
        slash.textContent = '/';
        item.append(slash);
      }
      const button = folderButton(step.name, step.ref, 'px-1 font-medium text-indigo-600 hover:underline dark:text-indigo-300');
      if (index === steps.length - 1) button.setAttribute('aria-current', 'page');
      item.append(button);
      return item;
    }));
  }

  function render(data) {
    current = data;
    el('browser').classList.remove('hidden');
    renderTrail(data.trail);
    el('list').replaceChildren(...data.folders.map((folder) => {
      const item = document.createElement('li');
      item.append(folderButton(
        folder.name,
        folder.ref,
        'w-full px-4 py-3 text-left text-sm font-medium text-gray-700 hover:bg-indigo-50 focus:bg-indigo-50 focus:outline-none dark:text-gray-200 dark:hover:bg-gray-700 dark:focus:bg-gray-700'
      ));
      return item;
    }));
    el('list').classList.toggle('hidden', data.folders.length === 0);
    el('status').textContent = data.truncated ? texts.truncated : (data.folders.length ? '' : texts.empty);
    let note = '';
    if (!data.can_create) note = texts.readOnly;
    else if (data.own_folders_only) note = texts.ownOnly;
    el('note').textContent = note;
    el('note').classList.toggle('hidden', !note);
    el('new').classList.toggle('hidden', !data.can_create);
    el('selected').textContent = data.path === '/' ? texts.top : data.path;
    el('save').disabled = false;
  }

  // ref null opens the folder the integration uses now.
  async function open(ref) {
    const turn = ++latest;
    wanted = ref;
    el('problem').classList.add('hidden');
    el('browser').classList.remove('hidden');
    el('status').textContent = texts.loading;
    el('save').disabled = true;
    try {
      const data = await api(`/folders${ref === null ? '' : `?folder=${encodeURIComponent(ref)}`}`);
      if (turn === latest) render(data);
    } catch (problem) {
      if (turn !== latest) return;
      if (current) render(current);
      showProblem(problem);
    }
  }

  el('retry').addEventListener('click', () => open(wanted));

  el('new').addEventListener('submit', async (event) => {
    event.preventDefault();
    const name = el('new-name').value.trim();
    if (!name || !current) return;
    const button = el('new').querySelector('button');
    button.disabled = true;
    el('problem').classList.add('hidden');
    try {
      const created = await api('/folders', send('POST', { parent: current.ref, name }));
      el('new-name').value = '';
      await open(created.ref);
    } catch (problem) {
      showProblem(problem);
    } finally {
      button.disabled = false;
    }
  });

  el('save').addEventListener('click', async () => {
    if (!current) return;
    const button = el('save');
    button.disabled = true;
    button.textContent = texts.saving;
    el('problem').classList.add('hidden');
    try {
      await api('/folder', send('PUT', { folder: current.ref }));
      window.location.href = root.dataset.return || '/integrations';
    } catch (problem) {
      button.disabled = false;
      button.textContent = texts.use;
      showProblem(problem);
    }
  });

  open(null);
})();
