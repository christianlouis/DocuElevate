// The new interface (#1750): what every page needs. No build step, no dependency.
// Pages use window.ui; all text goes into the page through textContent.
(function () {
  'use strict';

  const texts = document.body.dataset;
  let noticeTimer;
  let failed = false;

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  /** Call the app's own API. Resolves to the parsed answer, rejects with an Error that has a `status`. */
  async function api(path, { method = 'GET', body } = {}) {
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-CSRF-Token'] = csrfToken();
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      const error = new Error(`Request failed with status ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return response.status === 204 ? null : response.json();
  }

  /** Show a short message at the bottom. With `undo`, a button takes the last step back. */
  function notice(message, { undo } = {}) {
    clearTimeout(noticeTimer);
    const strip = document.getElementById('notice');
    strip.replaceChildren();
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
      else strip.replaceChildren();
    };
    noticeTimer = setTimeout(hide, undo ? 10000 : 6500);
  }

  function open(id) {
    const dialog = document.getElementById(id);
    if (dialog && !dialog.open) dialog.showModal();
    return dialog;
  }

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

  // A page without a picture keeps its drawn lines.
  function markMissing(image) {
    if (image.tagName === 'IMG') image.closest('.paper')?.classList.add('missing');
  }
  document.addEventListener('error', (event) => markMissing(event.target), true);
  document.querySelectorAll('.paper img').forEach((image) => {
    if (image.complete && !image.naturalWidth && image.currentSrc) markMissing(image);
  });

  const schemeButton = document.querySelector('[data-toggle-scheme]');
  if (schemeButton && document.documentElement.classList.contains('dark')) {
    schemeButton.querySelector('strong').textContent = schemeButton.dataset.light;
  }

  window.ui = { api, notice, open };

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
