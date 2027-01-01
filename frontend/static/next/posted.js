// A letter the person posted without DocuElevate (#1945), see next/_posted.html: save the note, delete it. The page is
// loaded again afterwards, because the direction, the matter and the suggested day may change with it.
(function () {
  'use strict';

  const { ui } = window;
  const form = document.getElementById('posted-form');
  const wrong = () => ui.notice(document.body.dataset.error);
  let busy = false;

  async function send(path, options) {
    if (busy) return;
    busy = true;
    try {
      await ui.api(path, options);
      location.reload();
    } catch {
      busy = false;
      wrong();
    }
  }

  form?.addEventListener('submit', (event) => {
    event.preventDefault();
    const { letter, receipt_id: receipt, ...body } = Object.fromEntries(new FormData(form));
    if (receipt) body.receipt_id = Number(receipt);
    send(`/api/files/${Number(letter)}/proofs`, { method: 'POST', body });
  });
  document.addEventListener('receiptpicked', ({ detail }) => {
    form.elements.receipt_id.value = detail.file_id;
    const shown = form.querySelector('[data-receipt-shown]');
    shown.textContent = shown.dataset.text.replace('{title}', () => detail.title);
    shown.hidden = false;
    form.querySelector('details').open = false;
  });
  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-posted-remove]');
    if (button) send(`/api/letter-proofs/${Number(button.dataset.postedRemove)}`, { method: 'DELETE' });
  });
})();
