// Compare two versions of a document page by page and use an earlier one again (components/document_history.html).
(() => {
  const compare = document.getElementById('versions-dialog');
  const use = document.getElementById('versions-use');

  async function call(address, options = {}) {
    const headers = { Accept: 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]')?.content;
    if (token) headers['X-CSRF-Token'] = token;
    const response = await fetch(address, { credentials: 'same-origin', headers, ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '');
    return data;
  }

  // --- compare -----------------------------------------------------------------------------------------------------
  let page = 1;
  const counts = {};
  const sides = compare ? [...compare.querySelectorAll('[data-side]')] : [];
  const chosen = side => side.querySelector('select').selectedOptions[0];
  const most = () => Math.max(1, ...sides.map(side => counts[chosen(side).value] || 1));

  function show() {
    page = Math.min(Math.max(page, 1), most());
    for (const side of sides) {
      const { value, dataset, text } = chosen(side);
      const paper = side.querySelector('.versions-paper');
      const address = `/api/files/${compare.dataset.file}/versions/${value}`;
      if (page > (counts[value] || 1)) {
        paper.textContent = compare.dataset.noPage;
        continue;
      }
      const picture = new Image();
      picture.alt = text;
      picture.addEventListener('error', () => picture.replaceWith(compare.dataset.noPage), { once: true });
      picture.src = dataset.looks === 'pages' ? `${address}/pages/${page}?width=1200` : `${address}/file`;
      paper.replaceChildren(picture);
    }
    compare.querySelector('[data-version-page]').textContent = compare.dataset.page
      .replace('{n}', page)
      .replace('{pages}', most());
    compare.querySelector('[data-leaf-version="-1"]').disabled = page <= 1;
    compare.querySelector('[data-leaf-version="1"]').disabled = page >= most();
  }

  async function load() {
    show();
    await Promise.all(
      sides.map(async side => {
        const { value } = chosen(side);
        if (counts[value]) return;
        try {
          counts[value] = (await call(`/api/files/${compare.dataset.file}/versions/${value}/pages`)).pages;
        } catch {
          counts[value] = 1; // the picture says that there is nothing to see
        }
      }),
    );
    show();
  }

  compare?.addEventListener('change', load);
  compare?.addEventListener('keydown', event => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!step || event.target.closest('select')) return;
    page += step;
    show();
  });

  // --- use again ---------------------------------------------------------------------------------------------------
  let number = null;
  const error = use?.querySelector('[data-use-error]');
  const save = use?.querySelector('[data-use-save]');

  save?.addEventListener('click', async () => {
    save.disabled = true;
    error.textContent = '';
    const file = use.dataset.file;
    try {
      const { message } = await call(`/api/files/${file}/versions/${number}/use`, { method: 'POST' });
      // The pictures of the pages keep their address: fetch them again, or the old ones show for another minute.
      const pictures = [...document.images].filter(one => one.src.includes(`/api/files/${file}/pages/`));
      await Promise.allSettled(pictures.map(one => fetch(one.src, { cache: 'reload' })));
      if (!message) return window.location.reload();
      error.textContent = message;
      use.addEventListener('close', () => window.location.reload(), { once: true });
    } catch (problem) {
      error.textContent = (!(problem instanceof TypeError) && problem.message) || use.dataset.failed;
      save.disabled = false;
    }
  });

  document.addEventListener('click', event => {
    const target = event.target.closest('button');
    if (!target) return;
    if (target.matches('[data-versions-close]')) target.closest('dialog').close();
    if (target.matches('[data-versions-compare]') && compare) {
      compare.showModal();
      load();
    }
    if (target.matches('[data-leaf-version]')) {
      page += Number(target.dataset.leafVersion);
      show();
    }
    if (target.matches('[data-version-use]') && use) {
      number = target.dataset.versionUse;
      use.querySelector('h2').textContent = use.dataset.title.replace('{name}', target.dataset.name);
      error.textContent = '';
      save.disabled = false;
      use.showModal();
    }
  });
})();
