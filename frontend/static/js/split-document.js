// "Split into letters" on the page of a document, in both interfaces. The server prepares the document for the split
// page, and the person cuts it there. Nothing is split here.
(() => {
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-split-document]');
    if (!button || button.disabled) return;
    const error = document.querySelector('[data-split-error]');
    error.hidden = true;
    button.disabled = true;
    try {
      const headers = { Accept: 'application/json' };
      const token = document.querySelector('meta[name="csrf-token"]')?.content;
      if (token) headers['X-CSRF-Token'] = token;
      const id = encodeURIComponent(button.dataset.splitDocument);
      const response = await fetch(`/api/document-splits/${id}/start`, {
        method: 'POST',
        credentials: 'same-origin',
        headers,
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok) {
        window.location.assign(`/files/splits?scan=${id}&cut=1`);
        return;
      }
      // Only a 409 carries a sentence for the person.
      error.textContent = response.status === 409 && typeof data.detail === 'string' ? data.detail : button.dataset.failed;
    } catch {
      error.textContent = button.dataset.failed;
    }
    error.hidden = false;
    button.disabled = false;
  });
  // "Back" may bring this page out of the browser's memory with the button still waiting.
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('[data-split-document]').forEach(button => { button.disabled = false; });
  });
})();
