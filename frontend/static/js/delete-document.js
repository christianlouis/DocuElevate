// The question before deleting documents (components/delete_choice.html): everywhere, or only in DocuElevate?
(function () {
  'use strict';

  const dialog = document.getElementById('delete-dialog');
  if (!dialog) return;
  const box = dialog.querySelector('.delete-choice');
  const texts = box.dataset;
  const looking = box.querySelector('[data-looking]');
  const choices = box.querySelector('[data-choices]');
  const note = box.querySelector('.delete-note');
  const button = (name) => box.querySelector(`[data-delete="${name}"]`);
  let answer = null;

  async function copiesOf(ids) {
    const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
    if (csrf) headers['X-CSRF-Token'] = csrf;
    const response = await fetch('/api/files/copies', {
      method: 'POST', headers, credentials: 'same-origin', body: JSON.stringify({ file_ids: ids }),
    });
    if (!response.ok) throw new Error(`Request failed with status ${response.status}`);
    return response.json();
  }

  /** Offer both ways when there are copies to delete, and say which ones stay anyway. */
  function show({ places, staying, others, unknown, proof_for: proofFor }) {
    const some = places.length > 0;
    button('everywhere').hidden = !some;
    button('here').hidden = !some;
    button('plain').hidden = some;
    if (some) {
      const names = places.join(', ');
      button('everywhere').querySelector('span').textContent = texts.everywhere.replace('{places}', () => names);
      button('here').querySelector('span').textContent = texts.here.replace('{places}', () => names);
    }
    const notes = [];
    if (unknown) notes.push(texts.unknown);
    if (staying.length) notes.push(texts.staying.replace('{places}', () => staying.join(', ')));
    if (others) notes.push(texts.others);
    if (proofFor) notes.push(texts.proof.replace('{count}', proofFor));
    note.textContent = notes.join(' ');
    note.hidden = !notes.length;
    looking.hidden = true;
    choices.hidden = false;
  }

  /**
   * Ask how to delete the documents `ids`.
   *
   * Resolves to `{ copies: true }` for everywhere, `{ copies: false }` for only here, and `null` when the person
   * closes the question.
   */
  window.askDelete = function (ids) {
    answer?.(null);
    const title = document.getElementById('delete-dialog-title');
    title.textContent = ids.length === 1 ? texts.one : texts.many.replace('{count}', ids.length);
    looking.hidden = false;
    choices.hidden = true;
    if (!dialog.open) dialog.showModal();
    return new Promise((resolve) => {
      answer = resolve;
      copiesOf(ids)
        .catch(() => ({ places: [], staying: [], others: false, unknown: true }))
        .then((found) => { if (answer === resolve) show(found); });
    });
  };

  function finish(value) {
    const resolve = answer;
    answer = null;
    if (dialog.open) dialog.close();
    resolve?.(value);
  }

  box.addEventListener('click', (event) => {
    const chosen = event.target.closest('[data-delete]')?.dataset.delete;
    if (chosen) finish(chosen === 'cancel' ? null : { copies: chosen === 'everywhere' });
  });
  dialog.addEventListener('click', (event) => { if (event.target === dialog) finish(null); });
  // Escape, or the cross in the new interface. The event comes a moment later: by then the next question may be open.
  dialog.addEventListener('close', () => { if (!dialog.open) finish(null); });
})();
