// The frame of the new interface (#1750, #1858): calls to the app's API, the strip for undo, dialogs, the account menu.
// Loaded by the pages of the new interface, before app.js, and by classic pages that are shown in the new frame.
// Pages use window.ui; all text goes into the page through textContent.
(function () {
  'use strict';

  const texts = document.body.dataset;
  let noticeTimer;
  let noticeGone;

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  /** Call the app's own API. Resolves to the parsed answer, rejects with an Error that has a `status` and maybe a `detail`. */
  async function api(path, { method = 'GET', body, keepalive = false } = {}) {
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-CSRF-Token'] = csrfToken();
    const form = body instanceof FormData; // the browser names the type itself, with the border between the parts
    if (body !== undefined && !form) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      keepalive,
      body: body === undefined || form ? body : JSON.stringify(body),
    });
    if (!response.ok) {
      const error = new Error(`Request failed with status ${response.status}`);
      error.status = response.status;
      error.detail = (await response.json().catch(() => null))?.detail; // untrusted text or a code, never HTML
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
    if (event.target.matches('[data-language]')) {
      try {
        await api('/api/i18n/language', { method: 'POST', body: { language: event.target.value } });
        location.reload();
      } catch {
        notice(texts.error);
      }
      return;
    }
    if (!event.target.matches('[data-working-tribe]')) return;
    try {
      await api('/api/tribes/active', { method: 'PUT', body: { tribe_id: event.target.value || null } });
      location.reload();
    } catch {
      event.target.value = event.target.querySelector('option[selected]')?.value ?? '';
      notice(texts.error);
    }
  });

  const schemeButton = document.querySelector('[data-toggle-scheme]');
  if (schemeButton && document.documentElement.classList.contains('dark')) {
    schemeButton.querySelector('strong').textContent = schemeButton.dataset.light;
  }

  window.ui = { api, notice, open };
})();
