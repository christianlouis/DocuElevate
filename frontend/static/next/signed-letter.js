// The electronically signed version of a filed letter (#2068): upload, look up again, remove. The page is then drawn anew.
(function () {
  'use strict';

  const { ui } = window;
  const place = document.getElementById('signed-letter');
  if (!place) return;
  const path = `/api/reply-drafts/${Number(document.getElementById('reply-data').dataset.draft)}/signed`;
  const wrong = document.getElementById('signed-wrong');
  let busy = false;

  async function run(call) {
    if (busy) return;
    busy = true;
    wrong.textContent = '';
    try {
      await call();
      location.reload();
    } catch (error) {
      wrong.textContent = typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
      busy = false;
    }
  }

  const input = place.querySelector('[data-signed-file]');
  input?.addEventListener('change', async () => {
    const body = new FormData();
    if (!input.files.length) return;
    body.append('file', input.files[0]);
    await run(() => ui.api(path, { method: 'PUT', body }));
    input.value = '';
  });

  place.addEventListener('click', (event) => {
    const step = event.target.closest('[data-signed-step]')?.dataset.signedStep;
    if (step === 'check') run(() => ui.api(`${path}/check`, { method: 'POST' }));
    if (step === 'remove') run(() => ui.api(path, { method: 'DELETE' }));
  });

  // The issuers are looked up in the background. A few looks, further apart each time, then the button is left.
  let wait = 3000;
  async function look() {
    try {
      const { signed } = await ui.api(path);
      if (!signed?.signers.some((one) => one.issuer_state === 'pending')) {
        if (!busy) location.reload();
        return;
      }
    } catch (error) {
      return;
    }
    wait *= 2;
    if (wait < 60000) setTimeout(look, wait);
  }
  if (place.dataset.signed?.includes('pending')) setTimeout(look, wait);
})();
