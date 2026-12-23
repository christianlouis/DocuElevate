// When and how open questions reach the person (#1587). Markup: account/notifications.html
document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('notification-plan');
  if (!form) return;
  const status = form.querySelector('[role="status"]');
  const button = form.querySelector('button[type="submit"]');
  const hour = (name) => (form.elements[name].value === '' ? null : Number(form.elements[name].value));

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const body = {
      digest_enabled: form.elements.digest_enabled.checked,
      digest_hour: hour('digest_hour'),
      quiet_from: hour('quiet_from'),
      quiet_to: hour('quiet_to'),
      push_enabled: form.elements.push_enabled.checked,
    };
    if ((body.quiet_from === null) !== (body.quiet_to === null)) {
      status.textContent = form.dataset.pair;
      return;
    }
    const csrf = document.querySelector('meta[name="csrf-token"]');
    button.disabled = true;
    try {
      const response = await fetch('/api/user-notifications/plan', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf ? csrf.content : '' },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(String(response.status));
      status.textContent = form.dataset.saved;
    } catch (error) {
      status.textContent = form.dataset.error;
    } finally {
      button.disabled = false;
    }
  });
});
