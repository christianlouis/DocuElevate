// "Post comes in" of the new interface (#1860): copies a mail address.
(function () {
  'use strict';

  document.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-address]');
    if (!button) return;
    try {
      await navigator.clipboard.writeText(button.dataset.address);
      window.ui.notice(button.dataset.done);
    } catch {
      window.ui.notice(document.body.dataset.error); // the address stands next to the button and can be marked by hand
    }
  });
})();
