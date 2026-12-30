// The first setup in the new interface (#1863): one step at a time. The requests are those of the classic wizards.
(function () {
  'use strict';

  const { api } = window.ui;
  const setup = document.getElementById('setup');
  const steps = [...document.querySelectorAll('form[data-step]')];
  const codes = JSON.parse(document.getElementById('setup-errors')?.textContent || '{}');

  function say(form, text) {
    const problem = form.querySelector('[data-problem]');
    problem.textContent = text || '';
    problem.hidden = !text;
    if (text) problem.scrollIntoView({ block: 'nearest' });
  }

  function reason(form, error) {
    if (!error.status) return setup?.dataset.network || document.body.dataset.error;
    if (error.status === 409 && form.dataset.conflict) return form.dataset.conflict;
    if (typeof error.detail === 'string') {
      if (Object.hasOwn(codes, error.detail)) return codes[error.detail];
      if ('detail' in form.dataset) return error.detail;
    }
    return form.dataset.failed || document.body.dataset.error;
  }

  const post = (path, body) => api(path, { method: 'POST', body });

  function show(form) {
    for (const step of steps) step.hidden = step !== form;
    say(form, '');
    form.querySelector('h1').focus({ preventScroll: true });
    scrollTo({ top: 0 });
  }

  /** Remember the step to go on with, and what was done or left out, then show it. */
  async function go(form, topic = {}) {
    await post('/api/onboarding/progress', { current_step: Number(form.dataset.step), ...topic });
    show(form);
  }

  /** The consent of a step. Without the box nothing is sent, because the account has given it before. */
  const consent = (form, fields) => (form.elements.accepted ? {
    accept_terms: fields.accepted === 'on',
    accept_privacy: fields.accepted === 'on',
    terms_version: fields.terms_version,
    privacy_version: fields.privacy_version,
  } : {});

  async function finish(form, fields, target) {
    const next = ['upload', 'start', 'guided'].includes(fields.next_step) ? fields.next_step : null;
    const answer = await post('/api/onboarding/complete', { ...consent(form, fields), next_step: next });
    location.assign(target || answer.redirect_url || '/');
  }

  const newestFile = async () => (await api('/api/files?per_page=1')).files?.[0]?.id || 0;

  /** The first letter comes by mail: show the own address and go on by itself when the letter is there. */
  async function waitForMail(form, fields) {
    const box = document.getElementById('first-mail');
    const before = await newestFile();
    if (!box.dataset.address) {
      box.dataset.address = (await post('/api/mail-address', { name: box.dataset.name, with_secret: true })).address;
    }
    box.querySelector('code').textContent = box.dataset.address;
    box.hidden = false;
    box.focus();
    const look = async () => {
      if (box.hidden) return;
      const newest = await newestFile().catch(() => before);
      if (newest <= before) return void setTimeout(look, 4000);
      await finish(form, fields, `/files/${newest}/process?onboarding=first-document`).catch((error) => say(form, reason(form, error)));
    };
    setTimeout(look, 4000);
  }

  /** What a step does before the next one. Returns the topic for the progress, or false to stay. */
  const before = {
    async 'step-account'(form, fields) {
      if (fields.password !== fields.password_confirm) {
        say(form, codes.password_mismatch);
        return false;
      }
      location.assign((await post('/api/onboarding/admin-account', fields)).redirect_url);
      return false;
    },
    async 'step-ai'(form, fields) {
      if (fields.kind === 'none') return { skipped_topic: 'ai' };
      if (fields.kind === 'ready') return { completed_topic: 'ai' };
      await post('/api/onboarding/ai', fields);
      await post('/api/onboarding/progress', { current_step: Number(form.dataset.step) + 1, completed_topic: 'ai' });
      location.reload(); // the step then says that AI is set up
      return false;
    },
    async 'step-intake'(form) {
      return Number(form.dataset.present) > 0 ? { completed_topic: 'intake' } : { skipped_topic: 'intake' };
    },
    async 'step-profile'(form, fields) {
      await post(form.dataset.save, { tribe_name: null, ...fields, ...consent(form, fields) });
      if (!('reload' in form.dataset)) return {};
      // The plans of the next step depend on the Tribe.
      await post('/api/onboarding/progress', { current_step: Number(steps[steps.indexOf(form) + 1].dataset.step) });
      location.reload();
      return false;
    },
    async 'step-plan'(form, fields) {
      if (!fields.subscription_tier) return {}; // nothing chosen: the account keeps the plan it has
      await post(form.dataset.save, {
        subscription_tier: fields.subscription_tier,
        billing_cycle: fields.yearly ? 'yearly' : 'monthly',
      });
      return {};
    },
  };

  async function submit(form, submitter) {
    const fields = Object.fromEntries(new FormData(form));
    if (submitter?.name) fields[submitter.name] = submitter.value; // which of two buttons
    const next = steps[steps.indexOf(form) + 1];
    if (!next && fields.destination === 'now') return location.assign('/integrations?onboarding=destination');
    if (!next && fields.next_step === 'mail') {
      return document.getElementById('first-mail').hidden ? waitForMail(form, fields) : finish(form, { ...fields, next_step: 'start' });
    }
    if (!next) return finish(form, fields);
    let topic = {};
    if (before[form.id]) topic = await before[form.id](form, fields);
    else if (form.dataset.topic) topic = { [Number(form.dataset.present) ? 'completed_topic' : 'skipped_topic']: form.dataset.topic };
    if (topic) await go(next, topic);
  }

  async function run(form, action) {
    const button = form.querySelector('[type="submit"]');
    if (button.disabled) return;
    button.disabled = true;
    say(form, '');
    try {
      await action();
    } catch (error) {
      say(form, reason(form, error));
    } finally {
      button.disabled = false;
    }
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form.matches('[data-step], [data-finish]')) return;
    event.preventDefault();
    run(form, () => submit(form, event.submitter));
  });

  document.addEventListener('click', (event) => {
    const storage = event.target.closest('[data-connect]');
    if (storage) {
      const form = storage.closest('form');
      run(form, async () => location.assign((await post('/api/onboarding/destination', { provider: storage.dataset.connect })).url));
      return;
    }
    if (!event.target.closest('[data-back]')) return;
    const form = event.target.closest('form');
    run(form, () => go(steps[steps.indexOf(form) - 1]));
  });

  // Fields that belong to one choice only; a disabled group is neither checked nor sent.
  function fit(form) {
    const chosen = form.querySelector('.option input:checked')?.value;
    for (const group of form.querySelectorAll('[data-kind]')) group.hidden = group.disabled = group.dataset.kind !== chosen;
    const provider = form.elements.provider?.value;
    const models = form.querySelectorAll('#model option');
    for (const model of models) model.hidden = model.disabled = model.dataset.provider !== provider;
    const list = document.getElementById('model');
    if (list?.selectedOptions[0]?.disabled !== false && models.length) list.value = [...models].find((one) => !one.disabled)?.value;
    const cycle = form.elements.yearly?.checked ? 'yearly' : 'monthly';
    for (const price of form.querySelectorAll('[data-cycle]')) price.hidden = price.dataset.cycle !== cycle;
  }
  document.addEventListener('change', (event) => {
    if (event.target.name === 'next_step') document.getElementById('first-mail')?.setAttribute('hidden', '');
    if (event.target.form?.matches('[data-step]')) fit(event.target.form);
  });
  steps.forEach(fit);

  const intake = document.getElementById('step-intake');
  const letter = document.getElementById('step-document');
  if (intake && letter) {
    api('/api/onboarding/status').then(({ integrations }) => {
      intake.dataset.present = integrations?.sources || 0;
      intake.querySelector('[data-connected]').hidden = !Number(intake.dataset.present);
      const filed = Number(integrations?.destinations) > 0;
      letter.querySelector('[data-connected]').hidden = !filed;
      const choice = letter.querySelector('[data-unconnected]');
      choice.hidden = choice.disabled = filed;
    }).catch(() => { /* the steps also work without the numbers */ });
  }

  // Everything that a click needs is there now.
  for (const button of document.querySelectorAll('[data-waits]')) button.disabled = false;
})();
