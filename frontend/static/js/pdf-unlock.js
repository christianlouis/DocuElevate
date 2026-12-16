function pdfUnlockChoices() {
  return {
    entries: [], selected: '', save: false, loadFailed: false,

    async init() {
      try {
        this.entries = await loadPdfPasswords();
        this.loadFailed = false;
      } catch {
        // A failed lookup must not prevent a manual unlock.
        this.loadFailed = true;
      }
    },
  };
}

// Leave the password in the input only until submission. Never store it in
// Alpine state, which can survive a failed request or a history navigation.
async function submitPdfPassword(form, ids, batch, trySaved = false) {
  const input = form.querySelector('input[type="password"]');
  const selected = form.querySelector('select')?.value;
  const label = form.querySelector('[data-save-as]')?.value.trim();
  const choice = trySaved ? { try_saved: true } : selected ? { password_id: Number(selected) }
    : { password: input.value, ...(label && { save_as: label }) };
  input.value = '';
  const path = batch ? 'unlock-batch' : ids[0] + '/unlock';
  const response = await fetch('/api/files/' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(batch ? { ...choice, file_ids: ids } : choice),
  });
  const data = await response.json();
  // A rate-limited batch can include successful files from the same call.
  if (!response.ok && !(batch && response.status === 429 && Array.isArray(data.unlocked))) {
    throw new Error(typeof data.detail === 'string' ? data.detail : form.dataset.error);
  }
  if (choice.save_as && !data.warning && (data.file_id || data.unlocked?.length)) {
    input.dispatchEvent(new CustomEvent('pdf-password-saved', { bubbles: true }));
  }
  return data;
}
