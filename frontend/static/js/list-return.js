// Remember the list in this tab only. File pages also live under /files/.
(() => {
  const key = 'docuelevate.listReturn';
  const isList = path => path === '/files' || path.startsWith('/attention/');

  if (isList(location.pathname)) {
    const rememberList = () => {
      try {
        sessionStorage.setItem(key, location.pathname + location.search);
      } catch {
        // Storage can be disabled. The links still work without it.
      }
    };
    rememberList();
    window.addEventListener('pageshow', event => {
      if (event.persisted) rememberList();
    });
    return;
  }

  let target;
  try {
    const stored = sessionStorage.getItem(key);
    if (!stored || !stored.startsWith('/') || stored.startsWith('//')) return;
    target = new URL(stored, location.origin);
    // Reject redirects and paths normalized by the browser (e.g. ../).
    if (target.origin !== location.origin || !isList(target.pathname) ||
        target.pathname + target.search !== stored) return;
  } catch {
    return;
  }

  for (const link of document.querySelectorAll('a[data-list-return]')) {
    link.href = target.pathname + target.search;
    if (target.pathname.startsWith('/attention/')) {
      link.querySelector('span').textContent = link.dataset.listReturn;
    }
  }
})();
