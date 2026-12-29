// Ask before a letter goes on whether its address exists (#2071). A page without the panel (switched off) goes on at once.
window.addressCheck = (function () {
  'use strict';

  const fields = ['street', 'zip', 'city', 'country'];
  const confirmed = new Set(); // what the person decided on this page is not asked again
  const only = (address) => Object.fromEntries(fields.map((key) => [key, address[key] || '']));
  const key = (address) => JSON.stringify(only(address));
  const line = (address) => `${address.street}, ${`${address.zip} ${address.city}`.trim()}`;

  /**
   * Return true when the letter can go on. Otherwise the panel is shown, and the choice of the person calls
   * `take(suggestion)` or `keep()`, which then go on themselves.
   */
  async function passes(address, { take, keep }) {
    if (!document.querySelector('[data-address-check]')) return true;
    hide();
    if (confirmed.has(key(address))) return true;
    let answer;
    try {
      const response = await fetch('/api/letters/addresses/check', {
        method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: key(address),
      });
      answer = response.ok ? await response.json() : { result: 'skipped' };
    } catch {
      return true; // the check never stops a letter
    }
    const panel = document.querySelector('[data-address-check]');
    if (!panel || !['corrected', 'unknown'].includes(answer.result)) return true;
    const corrected = answer.result === 'corrected';
    panel.querySelectorAll('[data-corrected]').forEach((part) => { part.hidden = !corrected; });
    panel.querySelector('[data-unknown]').hidden = corrected;
    if (corrected) {
      panel.querySelector('[data-mine]').textContent = line(only(address));
      panel.querySelector('[data-theirs]').textContent = line(answer.suggestion);
    }
    panel.querySelector('[data-take]').onclick = () => {
      confirmed.add(key({ ...address, ...answer.suggestion }));
      hide();
      take(answer.suggestion);
    };
    panel.querySelector('[data-keep]').onclick = () => {
      confirmed.add(key(address));
      hide();
      keep();
    };
    panel.hidden = false;
    panel.focus();
    panel.scrollIntoView({ block: 'nearest' });
    return false;
  }

  function hide() {
    const panel = document.querySelector('[data-address-check]');
    if (panel) panel.hidden = true;
  }

  // Another address makes the answer on the page old.
  document.addEventListener('input', (event) => {
    if (event.target.matches('[data-address]')) hide();
  });

  return { passes };
})();
