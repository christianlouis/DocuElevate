// The new interface (#1750): what every page needs. No build step, no dependency.
// Pages use window.ui; all text goes into the page through textContent.
(function () {
  'use strict';

  const texts = document.body.dataset;
  let noticeTimer;
  let noticeGone;
  let failed = false;

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  /** Call the app's own API. Resolves to the parsed answer, rejects with an Error that has a `status`. */
  async function api(path, { method = 'GET', body, keepalive = false } = {}) {
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-CSRF-Token'] = csrfToken();
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      keepalive,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      const error = new Error(`Request failed with status ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return response.status === 204 ? null : response.json();
  }

  /**
   * Show a short message at the bottom. With `undo`, a button takes the last step back. `gone` runs once when the
   * message disappears without that, so a step that cannot be taken back later can wait for it.
   */
  function notice(message, { undo, gone } = {}) {
    clearTimeout(noticeTimer);
    const strip = document.getElementById('notice');
    strip.replaceChildren();
    const before = noticeGone;
    noticeGone = gone;
    before?.();
    if (!message) return;
    const text = document.createElement('span');
    text.textContent = message;
    strip.append(text);
    if (undo) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = texts.undo;
      button.addEventListener('click', async () => {
        button.disabled = true;
        noticeGone = undefined;
        try {
          await undo();
          notice(texts.undone);
        } catch {
          notice(texts.error);
        }
      });
      strip.append(button);
    }
    const hide = () => {
      if (strip.matches(':focus-within, :hover')) noticeTimer = setTimeout(hide, 2000);
      else notice('');
    };
    noticeTimer = setTimeout(hide, undo ? 10000 : 6500);
  }

  function open(id) {
    const dialog = document.getElementById(id);
    if (dialog && !dialog.open) dialog.showModal();
    return dialog;
  }

  // ── Large view of the pages of a letter (macro `viewer` in next/_ui.html) ──
  const viewed = { file: 0, page: 1, pages: 1 };

  /** Show page `page` of `pages` of a file large, with buttons and arrow keys to turn the pages. */
  function view(file, page, pages) {
    if (page < 1 || page > pages) return;
    Object.assign(viewed, { file, page, pages });
    const dialog = document.getElementById('viewer');
    const image = dialog.querySelector('img');
    const counter = dialog.dataset.counter.replace('{n}', page).replace('{pages}', pages);
    image.removeAttribute('src'); // never show the previous page under the new number
    image.src = `/api/files/${encodeURIComponent(file)}/pages/${page}/thumbnail?width=1000`;
    image.alt = counter;
    dialog.querySelector('[role="status"]').textContent = counter;
    dialog.querySelector('[data-turn="-1"]').disabled = page === 1;
    dialog.querySelector('[data-turn="1"]').disabled = page === pages;
    open('viewer');
  }

  const turn = (step) => view(viewed.file, viewed.page + step, viewed.pages);
  document.getElementById('viewer')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-turn]');
    if (button) turn(Number(button.dataset.turn));
  });
  document.getElementById('viewer')?.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowLeft') turn(-1);
    else if (event.key === 'ArrowRight') turn(1);
  });

  async function setScheme(button) {
    const dark = document.documentElement.classList.toggle('dark');
    button.querySelector('strong').textContent = dark ? button.dataset.light : button.dataset.dark;
    const scheme = dark ? 'dark' : 'light';
    if (texts.signedIn !== '1') {
      try { localStorage.setItem('colorScheme', scheme); } catch { /* storage blocked: only this page */ }
      return;
    }
    try {
      await api('/api/profile', { method: 'PATCH', body: { preferred_theme: scheme } });
    } catch {
      notice(texts.error);
    }
  }

  async function openClassic() {
    try {
      await api('/api/profile', { method: 'PATCH', body: { preferred_interface: 'classic' } });
      location.reload();
    } catch {
      // Without an account, or when saving fails, the cookie of this address does the same for this browser.
      location.assign('/classic');
    }
  }

  document.addEventListener('click', (event) => {
    const dialog = event.target.closest('dialog');
    if (event.target === dialog) {
      const box = dialog.getBoundingClientRect();
      const inside = event.clientX >= box.left && event.clientX <= box.right
        && event.clientY >= box.top && event.clientY <= box.bottom;
      if (!inside) dialog.close();
      return;
    }
    const control = event.target.closest('[data-open], [data-close], [data-toggle-scheme], [data-classic]');
    if (!control) return;
    if ('open' in control.dataset) open(control.dataset.open);
    else if ('close' in control.dataset) dialog?.close();
    else if ('toggleScheme' in control.dataset) setScheme(control);
    else openClassic();
  });

  document.addEventListener('change', async (event) => {
    if (!event.target.matches('[data-working-tribe]')) return;
    try {
      await api('/api/tribes/active', { method: 'PUT', body: { tribe_id: event.target.value || null } });
      location.reload();
    } catch {
      event.target.value = event.target.querySelector('option[selected]')?.value ?? '';
      notice(texts.error);
    }
  });

  // A page without a picture keeps its drawn lines.
  function markMissing(image) {
    if (image.tagName === 'IMG') image.closest('.paper')?.classList.add('missing');
  }
  document.addEventListener('error', (event) => markMissing(event.target), true);
  document.querySelectorAll('.paper img').forEach((image) => {
    if (image.complete && !image.naturalWidth && image.currentSrc) markMissing(image);
  });

  // Pictures of pages drawn by a script. Every request holds a database connection on the server, so a large stack
  // loads only what comes into view, and three at a time.
  const queue = [];
  let loading = 0;

  function loadNext() {
    while (loading < 3 && queue.length) {
      const paper = queue.shift();
      if (!paper.isConnected) {
        nearby.observe(paper); // left the page meanwhile: try again when it is back in view
        continue;
      }
      loading += 1;
      const image = paper.querySelector('img');
      const finished = () => { loading -= 1; loadNext(); };
      image.addEventListener('load', finished, { once: true });
      image.addEventListener('error', finished, { once: true });
      image.src = paper.dataset.picture;
    }
  }

  const nearby = new IntersectionObserver((entries) => {
    entries.filter((entry) => entry.isIntersecting).forEach((entry) => {
      nearby.unobserve(entry.target);
      queue.push(entry.target);
    });
    loadNext();
  }, { rootMargin: '300px' });

  /** Put the picture at `url` into an empty `.paper` as soon as that comes near the visible part of the page. */
  function picture(paper, url) {
    const image = document.createElement('img');
    image.alt = '';
    image.decoding = 'async';
    paper.append(image);
    paper.dataset.picture = url;
    nearby.observe(paper);
  }

  const schemeButton = document.querySelector('[data-toggle-scheme]');
  if (schemeButton && document.documentElement.classList.contains('dark')) {
    schemeButton.querySelector('strong').textContent = schemeButton.dataset.light;
  }

  window.ui = { api, notice, open, picture, view };

  // Ready means that this file and the page's own scripts ran without an error. Otherwise the watchdog in
  // next/_rescue.html keeps its panel. Deferred scripts have all run when DOMContentLoaded fires.
  window.addEventListener('error', (event) => {
    const source = event.target?.tagName === 'SCRIPT' ? event.target.src : event.filename;
    if (source && source.startsWith(`${location.origin}/`)) failed = true;
  }, true);
  document.addEventListener('DOMContentLoaded', () => {
    if (!failed) window.uiReady?.();
  });
})();
