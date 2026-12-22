// "Where your documents are": switch a destination with a fixed year to a year template, or keep it (#1601).
(function () {
  const section = document.getElementById('fixed-years');
  if (!section) return;
  const csrf = document.querySelector('meta[name="csrf-token"]');
  section.addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const card = button.closest('[data-integration]');
    const buttons = card.querySelectorAll('button');
    const body = button.dataset.action === 'keep' ? { keep: true } : { folder: card.dataset.template };
    buttons.forEach((item) => { item.disabled = true; });
    try {
      const response = await fetch(`/api/integrations/${card.dataset.integration}/folder-template`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf ? csrf.content : '' },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(String(response.status));
      window.location.reload();
    } catch (error) {
      card.querySelector('[role="status"]').textContent = section.dataset.error;
      buttons.forEach((item) => { item.disabled = false; });
    }
  });
})();
