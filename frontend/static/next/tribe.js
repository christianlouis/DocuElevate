// Tribe page of the new interface (#1756): name, colour and invitations. Choosing a compartment is a plain link.
(function () {
  'use strict';

  // Old invitation links carry their secret behind the "#", which the server never sees. The classic page accepts them.
  if (location.hash.startsWith('#invite=')) {
    location.replace(`/account/tribes?ui=classic${location.hash}`);
    return;
  }
  const source = document.getElementById('tribe-data');
  if (!source) return;
  const { tribe, text } = JSON.parse(source.textContent);
  const base = `/api/tribes/${encodeURIComponent(tribe)}`;
  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  const failed = () => window.ui.notice(document.body.dataset.error);

  /** Take panel and shelf from the server, which decides what this person may see. */
  async function refresh(focus) {
    const response = await fetch(location.href, { credentials: 'same-origin' });
    const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
    ['.panel', '.shelf'].forEach((part) => {
      const other = fresh.querySelector(part);
      if (other) document.querySelector(part).replaceChildren(...other.childNodes);
    });
    if (focus) document.querySelector(focus)?.focus();
  }

  async function change(send, value, before, focus) {
    try {
      await send(value);
      await refresh(focus);
      window.ui.notice(text.saved, {
        undo: async () => {
          await send(before);
          await refresh(focus);
        },
      });
    } catch {
      failed();
    }
  }

  const saveName = (name) => window.ui.api('/api/profile', { method: 'PATCH', body: { display_name: name } });

  async function invite(form) {
    const wrong = document.getElementById('invite-wrong');
    const input = form.elements.mail;
    const button = form.querySelector('[type="submit"]');
    const mail = input.value.trim();
    wrong.textContent = '';
    if (!mail || !input.checkValidity()) {
      wrong.textContent = text.wrongMail;
      input.focus();
      return;
    }
    button.disabled = true;
    try {
      const answer = await window.ui.api(`${base}/invitations`, { method: 'POST', body: { invitee_id: mail } });
      await refresh();
      document.getElementById('invited-text').textContent = fill(answer.email_sent ? text.sent : text.notSent, { name: mail });
      const link = document.getElementById('invited-link');
      link.value = `${location.origin}/invite/${encodeURIComponent(answer.token)}`;
      document.getElementById('invited').hidden = false;
      link.focus();
      link.select();
    } catch (error) {
      wrong.textContent = error.status === 409 ? text.member : document.body.dataset.error;
      button.disabled = false;
      input.focus();
    }
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (form.id === 'invite-form') {
      event.preventDefault();
      invite(form);
    } else if (form.id === 'name-form') {
      event.preventDefault();
      const name = form.elements.name.value.trim();
      if (name && name !== form.dataset.stored) change(saveName, name, form.dataset.stored, '#name-form input');
    }
  });

  document.addEventListener('click', async (event) => {
    const control = event.target.closest('.swatch, [data-revoke], #copy-link');
    if (!control) return;
    if (control.id === 'copy-link') {
      const link = document.getElementById('invited-link');
      try {
        await navigator.clipboard.writeText(link.value);
        window.ui.notice(text.copied);
      } catch {
        link.select(); // the browser refuses: the link is selected and can be copied by hand
      }
    } else if ('revoke' in control.dataset) {
      control.disabled = true;
      try {
        await window.ui.api(`${base}/invitations/${Number(control.dataset.revoke)}/revoke`, { method: 'POST' });
        window.ui.notice(text.revoked);
        history.replaceState(null, '', `/account/tribes?tribe=${encodeURIComponent(tribe)}`);
        await refresh('#panel-title');
      } catch {
        control.disabled = false;
        failed();
      }
    } else {
      const { member, stored } = control.closest('fieldset').dataset;
      const { color } = control.dataset;
      if (color === stored) return;
      const save = (key) => window.ui.api(`${base}/members/${Number(member)}/color`, { method: 'PUT', body: { color: key } });
      change(save, color, stored, `.swatch[data-color="${CSS.escape(color)}"]`);
    }
  });
})();
