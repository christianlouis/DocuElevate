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
  let left = Number(texts.total);

  function count(step) {
    left += step;
    by('decisions-left').textContent = left > 1 ? texts.left.replace('{count}', left) : left === 1 ? texts.leftOne : '';
    const open = page.querySelector('.decision:not(.is-settled)');
    by('decisions-more').hidden = Boolean(open) || left < 1;
    by('decisions-none').hidden = Boolean(open) || left > 0;
  }

  /** Close the card with the choice on it, or open it again. */
  function settle(card, settled) {
    card.classList.toggle('is-settled', settled);
    part(card, 'open').hidden = settled;
    part(card, 'done').hidden = !settled;
    count(settled ? -1 : 1);
  }

  async function post(answer, keepalive) {
    const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
    if (csrf) headers['X-CSRF-Token'] = csrf;
    const response = await fetch(`/api/attention/items/${answer.item}/answer`, {
      method: 'POST', headers, credentials: 'same-origin', keepalive, body: JSON.stringify(answer.body),
    });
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
        const error = part(card, 'error');
        error.textContent = texts.failed;
        error.hidden = false;
        return false;
      } finally {
        sending.delete(run);
      }
    })();
    sending.add(run);
    return run;
  }

  function choose(card, body, words) {
    if (card.classList.contains('is-settled')) return;
    part(card, 'error').hidden = true;
    part(card, 'choice').textContent = words;
    part(card, 'result').textContent = texts.saving;
    const undo = card.querySelector('[data-undo]');
    undo.hidden = false;
    const answer = { item: card.dataset.item, body };
    // Nobody loses the button while they are on it.
    const due = () => {
      if (undo.matches(':focus-visible, :hover')) answer.timer = setTimeout(due, 2000);
      else send(card);
    };
    answer.timer = setTimeout(due, UNDO_MS);
    waiting.set(card, answer);
    settle(card, true);
    const next = page.querySelector('.decision:not(.is-settled) h2') || page.querySelector('.decisions-end:not([hidden]) :is(a, h2)');
    next?.focus({ preventScroll: true });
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
    else if (button.dataset.answer) {
      const pattern = 'skip' in button.dataset ? texts.skipped : texts.chosen;
      choose(card, { answer_key: button.dataset.answer }, pattern.replace('{answer}', () => button.dataset.label));
    }
  });

  page.addEventListener('submit', (event) => {
    event.preventDefault();
    const text = event.target.elements.text.value.trim();
    if (text) choose(event.target.closest('.decision'), { answer_key: 'own_words', text }, texts.chosen.replace('{answer}', () => text));
  });

  // A page without a picture shows none instead of a broken one; it may have failed before this script ran.
  page.querySelectorAll('.decision-page').forEach((link) => {
    const image = link.querySelector('img');
    const hide = () => { link.hidden = true; };
    if (image.complete && image.currentSrc && !image.naturalWidth) hide();
    else image.addEventListener('error', hide);
  });

  const sendAll = (keepalive) => [...waiting.keys()].forEach((card) => send(card, keepalive));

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
