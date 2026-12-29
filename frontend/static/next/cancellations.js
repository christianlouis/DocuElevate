// Cancellations until their confirmation is there (#2067): one step per click, then the page is drawn anew.
(function () {
  'use strict';

  const { ui } = window;
  let busy = false;

  async function step(place, name, { method = 'POST', body } = {}) {
    if (busy) return;
    busy = true;
    const wrong = document.getElementById('cancellation-wrong');
    wrong.textContent = '';
    try {
      const id = Number(place.closest('[data-cancellation]').dataset.cancellation);
      const answer = await ui.api(`/api/cancellations/${id}/${name}`, { method, body });
      if (name === 'ask') location.assign(`/reply-drafts/${Number(answer.draft_id)}`);
      else location.reload();
    } catch (error) {
      wrong.textContent = document.body.dataset.error;
      wrong.scrollIntoView({ block: 'center' });
      busy = false;
    }
  }

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-step]');
    if (!button) return;
    const { step: name, method, body } = button.dataset;
    step(button, name, { method, body: body && JSON.parse(body) });
  });

  document.addEventListener('submit', (event) => {
    if (!('until' in event.target.dataset)) return;
    event.preventDefault();
    step(event.target, 'wait', { body: Object.fromEntries(new FormData(event.target)) });
  });
})();
