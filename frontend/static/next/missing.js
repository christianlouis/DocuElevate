// Everything that is missing (#1948). An answer hides its line at once and is sent when the time to undo is over, see
// ui.later() in app.js.
(function () {
  'use strict';

  const page = document.getElementById('missing');
  const { ui } = window;

  function settle(button) {
    const line = button.closest('.gap');
    const group = line.closest('section');
    const shown = [...page.querySelectorAll('.gap')].filter((one) => one.checkVisibility());
    const next = shown[shown.indexOf(line) + 1] || shown[shown.indexOf(line) - 1];
    const show = (visible) => {
      line.hidden = !visible;
      group.hidden = !group.querySelector('.gap:not([hidden])');
      document.getElementById('nothing').hidden = Boolean(page.querySelector('.gap:not([hidden])'));
    };
    show(false);
    (next ? next.querySelector('.info') : page.querySelector('h1')).focus();
    const said = button.dataset.answer === 'there' ? page.dataset.saidThere : page.dataset.saidNotNeeded;
    ui.later(said.replace('{label}', () => line.dataset.label), {
      path: '/api/missing/answer',
      body: { keys: JSON.parse(line.dataset.keys), answer: button.dataset.answer },
      back: (error) => {
        if (error?.status === 404) return true; // it arrived in the meantime
        show(true);
        if (error) ui.notice(document.body.dataset.error);
        else button.focus();
        return false;
      },
    });
  }

  page.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-answer]');
    if (button) settle(button);
  });

  page.addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.target;
    const wrong = form.querySelector('.danger');
    wrong.textContent = '';
    try {
      await ui.api('/api/missing/portal', {
        method: 'PUT', body: { key: form.dataset.portal, url: form.elements.url.value.trim() || null },
      });
      await ui.settled?.();
      window.location.reload();
    } catch (error) {
      wrong.textContent = error?.status === 422 ? page.dataset.wrongAddress : document.body.dataset.error;
    }
  });
})();
