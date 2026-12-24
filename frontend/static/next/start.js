// The setup checklist on the start page of somebody who tries DocuElevate (#1507).
(function () {
  'use strict';

  const checklist = document.getElementById('setup-checklist');
  const remember = (action) => window.ui.api('/api/onboarding/start-checklist', { method: 'POST', body: { action } });

  checklist.querySelector('[data-dismiss]').addEventListener('click', () => {
    checklist.hidden = true;
    remember('dismiss').catch(() => { /* it comes back on the next visit; nothing is lost */ });
  });
  const result = checklist.querySelector('a[href^="/files/"]');
  result?.addEventListener('click', (event) => {
    event.preventDefault();
    const go = () => location.assign(result.href);
    remember('result_viewed').then(go, go);
  });
})();
