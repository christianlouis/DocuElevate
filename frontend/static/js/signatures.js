// "Check again" at the signatures of a document, in both interfaces. The answer comes from the background.
document.addEventListener('click', async event => {
  const button = event.target.closest('[data-check-signatures]');
  if (!button) return;
  const status = button.nextElementSibling;
  button.disabled = true;
  let done = false;
  try {
    const headers = { Accept: 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]')?.content;
    if (token) headers['X-CSRF-Token'] = token;
    const id = encodeURIComponent(button.dataset.checkSignatures);
    const response = await fetch(`/api/files/${id}/signatures/check`, { method: 'POST', credentials: 'same-origin', headers });
    done = response.ok;
  } catch {
    // The text below says that it did not work.
  }
  status.textContent = done ? button.dataset.done : button.dataset.failed;
  status.hidden = false;
  button.disabled = done;
});
