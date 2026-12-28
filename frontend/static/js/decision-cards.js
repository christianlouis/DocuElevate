// Decision cards (components/decision_cards.html). A tap closes the card and shows the choice. The answer is sent when
// the time to take it back is over, or when the person leaves the page, because some answers cannot be fetched back.
(function () {
  'use strict';

  const page = document.getElementById('decisions');
  if (!page) return;

  const UNDO_MS = 10000;
  const texts = page.dataset;
  const waiting = new Map(); // card -> answer that is not sent yet
  const sending = new Set();
  const by = (id) => document.getElementById(id);
  const part = (card, name) => card.querySelector(`.decision-${name}`);

  const number = (value) => value.toLocaleString(texts.locale);

  /** Say how many cards on the page are left, and what comes after them. */
  function count() {
    const cards = page.querySelectorAll('.decision').length;
    const done = page.querySelectorAll('.decision.is-settled').length;
    const round = cards - done;
    const more = texts.more === 'true';
    by('decisions-left').textContent = round > 1 ? texts.left.replace('{count}', number(round)) : round === 1 ? texts.leftOne : '';
    by('decisions-bar').max = cards || 1;
    by('decisions-bar').value = done;
    by('decisions-answered').textContent = texts.answered.replace('{done}', done).replace('{count}', cards);
    by('decisions-more').hidden = !more;
    by('decisions-more').querySelector('h2').hidden = round > 0;
    by('decisions-none').hidden = round > 0 || more;
  }

  /** Close the card with the choice on it, or open it again. */
  function settle(card, settled) {
    card.classList.toggle('is-settled', settled);
    part(card, 'open').hidden = settled;
    part(card, 'done').hidden = !settled;
    count();
  }

  function request(path, body, keepalive, method = 'POST') {
    const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
    if (csrf) headers['X-CSRF-Token'] = csrf;
    return fetch(path.startsWith('/') ? path : `/api/attention/${path}`, {
      method, headers, credentials: 'same-origin', keepalive, body: JSON.stringify(body),
    });
  }

  /** Do what settles the question, such as saving corrected details. The server closes the question with it. */
  async function act({ path, method, body, said }, keepalive) {
    const response = await request(path, body, keepalive, method);
    if (!response.ok) throw new Error(`Request failed with status ${response.status}`);
    return said;
  }

  async function post(answer, keepalive) {
    if (answer.act) return act(answer.act, keepalive);
    const response = await request(`items/${answer.item}/answer`, answer.body, keepalive);
    // Settled somewhere else meanwhile, for example in the app: the card is done here as well.
    if (response.status === 404 || response.status === 409) return texts.settled;
    if (!response.ok) throw new Error(`Request failed with status ${response.status}`);
    return (await response.json()).confirmation || '';
  }

  /** Send the answer of a closed card. Resolves to whether that is settled. */
  function send(card, keepalive = false) {
    const answer = waiting.get(card);
    if (!answer) return Promise.resolve(true);
    clearTimeout(answer.timer);
    waiting.delete(card);
    card.querySelector('[data-undo]').hidden = true;
    const run = (async () => {
      try {
        part(card, 'result').textContent = await post(answer, keepalive);
        return true;
      } catch {
        settle(card, false);
        fail(card);
        return false;
      } finally {
        sending.delete(run);
      }
    })();
    sending.add(run);
    return run;
  }

  const focusNext = () => {
    const next = page.querySelector('.decision:not(.is-settled) h2') || page.querySelector('.decisions-end:not([hidden]) :is(a, h2:not([hidden]))');
    next?.focus({ preventScroll: true });
  };

  function fail(card) {
    const error = part(card, 'error');
    error.textContent = texts.failed;
    error.hidden = false;
  }

  // -- one question on one card ------------------------------------------------

  function choose(card, body, words, action = null) {
    if (card.classList.contains('is-settled')) return;
    part(card, 'error').hidden = true;
    part(card, 'choice').textContent = words;
    part(card, 'result').textContent = texts.saving;
    const undo = card.querySelector('[data-undo]');
    undo.hidden = false;
    const answer = { item: card.dataset.item, body, act: action };
    // Nobody loses the button while they are on it.
    const due = () => {
      if (undo.matches(':focus-visible, :hover')) answer.timer = setTimeout(due, 2000);
      else send(card);
    };
    answer.timer = setTimeout(due, UNDO_MS);
    waiting.set(card, answer);
    settle(card, true);
    focusNext();
  }

  function takeBack(card) {
    const answer = waiting.get(card);
    if (!answer) return;
    clearTimeout(answer.timer);
    waiting.delete(card);
    settle(card, false);
    card.querySelector('h2').focus({ preventScroll: true });
  }

  page.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    const card = button?.closest('.decision');
    if (!card) return;
    if ('undo' in button.dataset) takeBack(card);
    else if (button.dataset.suggest) suggest(button);
    else if (button.dataset.send) {
      const words = texts.chosen.replace('{answer}', () => button.dataset.label);
      choose(card, null, words, { said: texts.sent, ...JSON.parse(button.dataset.send) });
    } else if (button.dataset.answer) {
      const pattern = 'skip' in button.dataset ? texts.skipped : texts.chosen;
      const words = pattern.replace('{answer}', () => button.dataset.label);
      choose(card, { answer_key: button.dataset.answer }, words);
    }
  });

  // -- details to check, corrected on the card ----------------------------------

  const inputs = (form) => [...form.querySelectorAll('input')];
  const changed = (form) => inputs(form).filter((input) => input.value.trim() !== input.defaultValue);

  const inWords = (day, dateStyle) => new Date(`${day}T12:00:00`).toLocaleDateString(texts.locale, { dateStyle });

  /** With a correction there is one thing to do: save it. Without one, "that is right" is the answer. */
  function showSave(form) {
    const any = changed(form).length > 0;
    form.querySelector('[type="submit"]').hidden = !any;
    part(form.closest('.decision'), 'options').hidden = any;
    // The browser decides whether the field starts with the day or the month, so the date is written out below it.
    inputs(form).filter((input) => input.type === 'date').forEach((input) => {
      const words = input.parentElement.querySelector('.decision-day');
      words.textContent = input.value ? inWords(input.value, 'full') : '';
      words.hidden = !input.value;
      input.parentElement.querySelectorAll('[data-suggest]').forEach((button) => {
        button.setAttribute('aria-pressed', String(button.dataset.suggest === input.value));
      });
    });
  }

  /** Put a suggested day into its field; a second tap takes it out again. Nothing is saved before "Save". */
  function suggest(button) {
    const input = button.closest('.decision-field').querySelector('input');
    input.value = input.value === button.dataset.suggest ? input.defaultValue : button.dataset.suggest;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  page.addEventListener('input', (event) => {
    const form = event.target.closest('.decision-fields');
    if (form) showSave(form);
  });
  // The browser may bring back what was typed before the page was left.
  window.addEventListener('pageshow', () => page.querySelectorAll('.decision-fields').forEach(showSave));

  function correct(form) {
    const edits = changed(form);
    if (!edits.length) return;
    const words = edits.map((input) => {
      const value = input.value.trim();
      const shown = input.type === 'date' && value ? inWords(value, 'medium') : value;
      return `${input.labels[0].textContent}: ${shown || texts.emptied}`;
    });
    choose(form.closest('.decision'), null, texts.changed.replace('{details}', () => words.join(', ')), {
      path: `/api/files/${form.dataset.file}/metadata`, method: 'PATCH', said: texts.saved,
      body: Object.fromEntries(edits.map((input) => [input.name, input.value.trim()])),
    });
  }

  page.addEventListener('submit', (event) => {
    event.preventDefault();
    if (event.target.matches('.decision-fields')) {
      correct(event.target);
      return;
    }
    const text = event.target.elements.text.value.trim();
    if (text) choose(event.target.closest('.decision'), { answer_key: 'own_words', text }, texts.chosen.replace('{answer}', () => text));
  });

  // A page without a picture shows none instead of a broken one; it may have failed before this script ran.
  function watchPicture(link) {
    const image = link.querySelector('img');
    const hide = () => { link.hidden = true; };
    if (image.complete && image.currentSrc && !image.naturalWidth) hide();
    else image.addEventListener('error', hide);
  }

  function prepare(card) {
    card.querySelectorAll('.decision-page').forEach(watchPicture);
    card.querySelectorAll('.decision-fields').forEach(showSave);
  }
  page.querySelectorAll('.decision').forEach(prepare);

  // Whoever looks at a document and comes back finds its question first instead of a new page from the top.
  page.addEventListener('click', (event) => {
    const card = event.target.closest('a[href]') && event.target.closest('[data-item]');
    if (!card) return;
    const here = new URL(location.href);
    here.searchParams.set('first', card.dataset.item);
    history.replaceState(history.state, '', here);
  });

  const sendAll = (keepalive) => [...waiting.keys()].forEach((card) => send(card, keepalive));

  // -- the next round, below what is still open -----------------------------------

  async function loadMore(link) {
    const error = by('decisions-more').querySelector('[role="alert"]');
    error.hidden = true;
    link.setAttribute('aria-disabled', 'true');
    try {
      sendAll(false);
      await Promise.all([...sending]);
      // The server leaves out exactly the questions that are still open here, so what arrived meanwhile comes too.
      const open = [...page.querySelectorAll('.decision:not(.is-settled)')];
      const address = new URL(link.href);
      const shown = open.map((card) => card.dataset.item);
      address.searchParams.set('shown', shown.join(','));
      const response = await fetch(address, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
      if (!response.ok || response.redirected) throw new Error(`Request failed with status ${response.status}`);
      const next = new DOMParser().parseFromString(await response.text(), 'text/html').getElementById('decisions');
      const known = new Set(open.map((card) => card.getAttribute('aria-labelledby')));
      const fresh = [...next.querySelectorAll('.decision')].filter((card) => !known.has(card.getAttribute('aria-labelledby')));
      page.querySelectorAll('.decision.is-settled').forEach((card) => card.remove());
      by('decisions-more').before(...fresh);
      fresh.forEach(prepare);
      texts.more = next.dataset.more;
      link.textContent = next.querySelector('#decisions-more a').textContent;
      count();
      (fresh[0]?.querySelector('h2') || page.querySelector('.decisions-end:not([hidden]) h2:not([hidden])'))?.focus();
    } catch {
      error.hidden = false;
    } finally {
      link.removeAttribute('aria-disabled');
    }
  }

  by('decisions-more').querySelector('a').addEventListener('click', (event) => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    if (!event.currentTarget.hasAttribute('aria-disabled')) loadMore(event.currentTarget);
  });

  // A link waits until the answers have arrived, so that the next page already knows them.
  document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.target || (!waiting.size && !sending.size)) return;
    event.preventDefault();
    sendAll(false);
    const arrived = await Promise.all([...sending]);
    if (arrived.every(Boolean)) location.assign(link.href);
  });
  window.addEventListener('pagehide', () => sendAll(true));
})();
