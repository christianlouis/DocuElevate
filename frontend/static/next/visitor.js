// Pages for people without an account in the new interface (#1863): sending a form to the API and saying what happened.
(function () {
  'use strict';

  const { api } = window.ui;

  function say(form, text) {
    const problem = form.querySelector('[data-problem]');
    problem.textContent = text || '';
    problem.hidden = !text;
    if (text) problem.scrollIntoView({ block: 'nearest' });
  }

  /** The fields as the API wants them: a tick is true or false, an empty field that may stay empty is null. */
  function values(form) {
    const body = {};
    for (const field of form.elements) {
      if (!field.name || field.disabled) continue;
      if (field.type === 'checkbox') body[field.name] = field.checked;
      else body[field.name] = field.value || null;
    }
    return body;
  }

  function reason(form, error) {
    if (!error.status) return document.body.dataset.network;
    if ('detail' in form.dataset) {
      const said = Array.isArray(error.detail) ? error.detail.map((one) => one.msg).filter(Boolean).join(' ') : error.detail;
      if (typeof said === 'string' && said) return said;
    }
    return form.dataset.failed || document.body.dataset.error;
  }

  async function send(form) {
    const body = values(form);
    const same = form.dataset.same?.split(' ');
    if (same && body[same[0]] !== body[same[1]]) return say(form, form.dataset.mismatch);
    try {
      const answer = await api(form.dataset.send, { method: 'POST', body });
      if (form.dataset.done) {
        form.hidden = true;
        const done = document.getElementById(form.dataset.done);
        done.hidden = false;
        done.focus();
      } else {
        location.assign(answer.email_verification_required ? '/verify-email-sent' : '/login?message_key=auth.account_created_success');
      }
    } catch (error) {
      say(form, reason(form, error));
    }
  }

  /** Fetch a shared file with its password in the body, so that it never stands in an address or a log. */
  async function fetchShared(form) {
    let response;
    try {
      response = await fetch(form.dataset.share, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content },
        body: JSON.stringify({ password: form.elements.password.value }),
      });
      if (!response.ok) return say(form, response.status === 403 ? form.dataset.wrong : form.dataset.gone);
      const link = document.createElement('a');
      link.href = URL.createObjectURL(await response.blob());
      const names = response.headers.get('content-disposition') || '';
      const encoded = names.match(/filename\*=utf-8''([^;]+)/i)?.[1];
      link.download = encoded ? decodeURIComponent(encoded) : names.match(/filename="([^"]+)"/)?.[1] || 'document';
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch {
      say(form, document.body.dataset.network);
    }
  }

  document.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!form.matches('[data-send], [data-share]')) return;
    event.preventDefault();
    const button = form.querySelector('[type="submit"]');
    if (button.disabled) return;
    button.disabled = true;
    say(form, '');
    try {
      await (form.dataset.send ? send(form) : fetchShared(form));
    } finally {
      button.disabled = false;
    }
  });

  window.uiReady?.();
})();
