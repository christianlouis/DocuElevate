// frontend/static/js/common.js

// ---------------------------------------------------------------------------
// HTML Sanitization
// ---------------------------------------------------------------------------
function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

window.escapeHtml = escapeHtml;

// ---------------------------------------------------------------------------
// CSRF token helper
// ---------------------------------------------------------------------------
// Read the CSRF token from the <meta name="csrf-token"> tag injected by the
// server into base.html for every authenticated page.
function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute('content') : '';
}

// Wrap the native fetch() so that every state-changing request automatically
// includes the X-CSRF-Token header without requiring callers to remember it.
(function patchFetch() {
  const _CSRF_METHODS = new Set(['POST', 'PUT', 'DELETE', 'PATCH']);
  const _originalFetch = window.fetch;
  window.fetch = function (input, init) {
    init = init || {};
    const method = (init.method || 'GET').toUpperCase();
    if (_CSRF_METHODS.has(method)) {
      const token = getCsrfToken();
      if (token) {
        // Merge headers so a caller-supplied X-CSRF-Token is not overwritten,
        // but add the token when no override is present.
        const headers = Object.assign({}, init.headers || {});
        if (!headers['X-CSRF-Token']) {
          headers['X-CSRF-Token'] = token;
        }
        init.headers = headers;
      }
    }
    return _originalFetch.call(this, input, init);
  };
})();

// ---------------------------------------------------------------------------
// Dark mode
// ---------------------------------------------------------------------------
// Preference is stored in localStorage under the key 'colorScheme'.
// Values: 'dark' | 'light'  (absence means "follow server/system default").
// The anti-flash <script> in base.html applies the class before page paint.
// ---------------------------------------------------------------------------

/**
 * Sync the icon and label of both desktop and mobile toggle buttons to the
 * current dark-mode state.
 */
function _updateDarkModeButtons() {
  const isDark = document.documentElement.classList.contains('dark');

  // Desktop button
  const btn = document.getElementById('darkModeToggle');
  if (btn) {
    const icon = btn.querySelector('i');
    if (icon) {
      icon.className = isDark ? 'fas fa-sun' : 'fas fa-moon';
    }
    const label = isDark
      ? (btn.getAttribute('data-label-to-light') || 'Switch to light mode')
      : (btn.getAttribute('data-label-to-dark') || 'Switch to dark mode');
    btn.setAttribute('title', label);
    btn.setAttribute('aria-label', label);
  }

  // Mobile button
  const mobileIcon = document.getElementById('darkModeIconMobile');
  if (mobileIcon) {
    mobileIcon.className = isDark ? 'fas fa-sun mr-2' : 'fas fa-moon mr-2';
  }
  const mobileText = document.getElementById('darkModeTextMobile');
  if (mobileText) {
    mobileText.textContent = isDark
      ? (mobileText.getAttribute('data-label-light') || 'Light Mode')
      : (mobileText.getAttribute('data-label-dark') || 'Dark Mode');
  }
}

/** True when a signed-in account's choices are saved in its profile instead of this browser. */
function _uiPrefsBelongToAccount() {
  return document.documentElement.getAttribute('data-signed-in') === '1';
}

/**
 * Save UI preferences to the signed-in account's profile.
 * Only the given fields are sent, so nothing else in the profile changes.
 * @param {Object} fields - e.g. {preferred_theme: 'dark'} or {preferred_design: ''}
 * @returns {Promise<boolean>} true when the server accepted the change
 */
function saveUiPrefs(fields) {
  return fetch('/api/profile', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  }).then(function (res) { return res.ok; }).catch(function () { return false; });
}

/**
 * Apply a colour scheme ('light', 'dark', 'system' or '' for the instance default).
 * Does not save anything.
 */
function applyColorScheme(scheme) {
  var root = document.documentElement;
  var effective = scheme || root.getAttribute('data-color-scheme-default') || 'system';
  var dark = effective === 'dark'
    || (effective === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  root.classList.toggle('dark', dark);
  _updateDarkModeButtons();
}

/**
 * Toggle dark mode. Signed in, the choice is saved to the account profile;
 * otherwise it is kept in this browser. Called from the navbar buttons.
 */
function toggleDarkMode() {
  const root = document.documentElement;
  const isDark = root.classList.toggle('dark');
  const scheme = isDark ? 'dark' : 'light';
  _updateDarkModeButtons();
  if (_uiPrefsBelongToAccount()) {
    const previous = root.getAttribute('data-color-scheme-account') || '';
    root.setAttribute('data-color-scheme-account', scheme);
    saveUiPrefs({ preferred_theme: scheme }).then(function (ok) {
      if (!ok) {
        root.setAttribute('data-color-scheme-account', previous);
        applyColorScheme(previous);
      }
    });
    return;
  }
  try { localStorage.setItem('colorScheme', scheme); } catch (e) { /* storage blocked */ }
}

// Initialise button state once the DOM is ready.
document.addEventListener('DOMContentLoaded', function () {
  _updateDarkModeButtons();
});

// React to OS-level changes when the effective choice is "system".
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () {
  var root = document.documentElement;
  var scheme = root.getAttribute('data-color-scheme-account') || '';
  if (!scheme && !_uiPrefsBelongToAccount()) {
    try { scheme = localStorage.getItem('colorScheme') || ''; } catch (e) { scheme = ''; }
  }
  scheme = scheme || root.getAttribute('data-color-scheme-default') || 'system';
  if (scheme === 'system') {
    applyColorScheme('system');
  }
});

// ---------------------------------------------------------------------------
// UI theme
// Stored in localStorage under 'uiTheme'. Absence means "use the server
// default" (data-theme-default on <html>, from the UI_THEME setting).
// ---------------------------------------------------------------------------

var UI_THEMES = ['docuelevate', 'calm', 'paper', 'precision', 'classic'];

/**
 * Apply a theme and remember it in this browser.
 * Pass an empty string to go back to the server default.
 * @param {string} name - one of UI_THEMES, or '' for the default
 * @returns {string} the theme now in effect
 */
function setUiTheme(name) {
  var root = document.documentElement;
  var fallback = root.getAttribute('data-theme-default') || 'docuelevate';
  var known = name && UI_THEMES.indexOf(name) !== -1;
  var effective = known ? name : fallback;
  root.setAttribute('data-theme', effective);
  if (_uiPrefsBelongToAccount()) {
    root.setAttribute('data-theme-account', known ? name : '');
    return effective;
  }
  try {
    if (known) { localStorage.setItem('uiTheme', name); } else { localStorage.removeItem('uiTheme'); }
  } catch (e) { /* storage blocked */ }
  return effective;
}

/** The design chosen for this account or browser, or '' when it follows the default. */
function getStoredUiTheme() {
  if (_uiPrefsBelongToAccount()) {
    return document.documentElement.getAttribute('data-theme-account') || '';
  }
  var stored = '';
  try { stored = localStorage.getItem('uiTheme') || ''; } catch (e) { stored = ''; }
  return UI_THEMES.indexOf(stored) !== -1 ? stored : '';
}

/** The colour scheme chosen for this account or browser, or '' when it follows the default. */
function getStoredColorScheme() {
  if (_uiPrefsBelongToAccount()) {
    return document.documentElement.getAttribute('data-color-scheme-account') || '';
  }
  try { return localStorage.getItem('colorScheme') || ''; } catch (e) { return ''; }
}

// ---------------------------------------------------------------------------
// Account avatar
// ---------------------------------------------------------------------------
// The account menu itself is rendered by the server (base.html, from
// app/views/main_nav.py).  This only swaps the initial shown in the avatar
// circle for the profile picture, once that picture has loaded.
(async function () {
  const slots = document.querySelectorAll('[data-user-avatar]');
  if (!slots.length) return;
  try {
    const response = await fetch('/api/auth/whoami');
    if (!response.ok) return;
    const data = await response.json();
    if (!data || typeof data.picture !== 'string' || !data.picture) return;
    slots.forEach(function (slot) {
      const img = document.createElement('img');
      img.alt = '';
      img.className = 'absolute inset-0 h-full w-full rounded-full object-cover';
      img.addEventListener('load', function () {
        slot.textContent = '';
        slot.appendChild(img);
      });
      img.src = data.picture;
    });
  } catch (_err) {
    // The initial stays in place when the picture cannot be loaded.
  }
})();

// ---------------------------------------------------------------------------
// Times in the reader's time zone
// ---------------------------------------------------------------------------
// The server renders stored times as <time data-local-time> in UTC (local_time() in
// app/views/base.py), because only the browser knows the reader's time zone.
// Call it again for content that a page loads later.
window.showLocalTimes = function (root = document) {
  const locale = document.documentElement.lang || undefined;
  root.querySelectorAll('time[data-local-time]').forEach(function (element) {
    const value = new Date(element.dateTime);
    if (Number.isNaN(value.getTime())) return;
    const timeStyle = element.dataset.localTime === 'seconds' ? 'medium' : 'short';
    element.textContent = value.toLocaleString(locale, { dateStyle: 'medium', timeStyle });
  });
};
window.showLocalTimes();

// ---------------------------------------------------------------------------
// Choice of a file (components/file_input.html)
// ---------------------------------------------------------------------------
(function () {
  const show = (picker) => {
    const name = picker.querySelector('[data-file-name]');
    const files = [...picker.querySelector('input[type="file"]').files];
    name.textContent = files.map((file) => file.name).join(', ') || name.dataset.none;
  };
  const pickerOf = (event) => event.target.closest?.('[data-file-picker]');

  document.addEventListener('change', (event) => {
    const picker = pickerOf(event);
    if (picker) show(picker);
  });
  document.addEventListener('reset', (event) => {
    // The fields are empty only after this event.
    setTimeout(() => event.target.querySelectorAll('[data-file-picker]').forEach(show));
  });
  document.addEventListener('dragover', (event) => {
    if (pickerOf(event)) event.preventDefault();
  });
  document.addEventListener('drop', (event) => {
    const picker = pickerOf(event);
    if (!picker) return;
    event.preventDefault();
    const input = picker.querySelector('input[type="file"]');
    if (input.disabled || event.dataTransfer.files.length !== 1) return;
    input.files = event.dataTransfer.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
  });
})();
