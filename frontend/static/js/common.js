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
    const label = isDark ? 'Switch to light mode' : 'Switch to dark mode';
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
    mobileText.textContent = isDark ? 'Light Mode' : 'Dark Mode';
  }
}

/**
 * Toggle dark mode and persist the choice to localStorage.
 * Called from the navbar button (onclick="toggleDarkMode()").
 */
function toggleDarkMode() {
  const isDark = document.documentElement.classList.toggle('dark');
  localStorage.setItem('colorScheme', isDark ? 'dark' : 'light');
  _updateDarkModeButtons();
}

// Initialise button state once the DOM is ready.
document.addEventListener('DOMContentLoaded', function () {
  _updateDarkModeButtons();
});

// React to OS-level theme changes when the user has not explicitly chosen a
// scheme (no localStorage value means "follow the server/system default").
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function (e) {
  if (localStorage.getItem('colorScheme')) {
    return; // User has an explicit preference; ignore OS changes.
  }
  var serverDefault = document.documentElement.getAttribute('data-color-scheme-default') || 'system';
  if (serverDefault !== 'system') {
    return; // Admin has forced a specific scheme; ignore OS changes.
  }
  if (e.matches) {
    document.documentElement.classList.add('dark');
  } else {
    document.documentElement.classList.remove('dark');
  }
  _updateDarkModeButtons();
});

// ---------------------------------------------------------------------------
// UI theme
// Stored in localStorage under 'uiTheme'. Absence means "use the server
// default" (data-theme-default on <html>, from the UI_THEME setting).
// ---------------------------------------------------------------------------

var UI_THEMES = ['calm', 'paper', 'precision', 'classic'];

/**
 * Apply a theme and remember it in this browser.
 * Pass an empty string to go back to the server default.
 * @param {string} name - one of UI_THEMES, or '' for the default
 * @returns {string} the theme now in effect
 */
function setUiTheme(name) {
  var root = document.documentElement;
  var fallback = root.getAttribute('data-theme-default') || 'calm';
  if (name && UI_THEMES.indexOf(name) !== -1) {
    localStorage.setItem('uiTheme', name);
    root.setAttribute('data-theme', name);
    return name;
  }
  localStorage.removeItem('uiTheme');
  root.setAttribute('data-theme', fallback);
  return fallback;
}

/** The theme the user picked in this browser, or '' when they follow the default. */
function getStoredUiTheme() {
  var stored = localStorage.getItem('uiTheme') || '';
  return UI_THEMES.indexOf(stored) !== -1 ? stored : '';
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
