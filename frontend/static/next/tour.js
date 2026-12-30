// The short tour of the new interface (next/_tour.html): points at one part of the header after the other.
(function () {
  'use strict';

  const tour = document.getElementById('tour');
  if (!tour) return;
  const spot = tour.querySelector('.tourspot');
  const card = tour.querySelector('.tourcard');
  const title = document.getElementById('tour-title');
  const [skip, back, next] = tour.querySelectorAll('button');
  const GAP = 14;
  let steps = [];
  let at = 0;

  /** The part of the header a step is about. "New post" is a button on wide screens and in the menu on phones. */
  const target = (step) => [...document.querySelectorAll(`#header [data-tour="${step.dataset.tourText}"]`)]
    .find((element) => element.getClientRects().length);

  function place() {
    const box = target(steps[at])?.getBoundingClientRect();
    if (!box) return;
    // A little larger than the target, with its frame inside the window.
    const { clientWidth } = document.documentElement;
    const left = Math.max(3, box.left - 6);
    const top = Math.max(3, box.top - 6);
    Object.assign(spot.style, {
      left: `${left}px`,
      top: `${top}px`,
      width: `${Math.min(clientWidth - 3, box.right + 6) - left}px`,
      height: `${Math.min(innerHeight - 3, box.bottom + 6) - top}px`,
    });
    const middle = box.left + box.width / 2 - card.offsetWidth / 2;
    card.style.left = `${Math.max(12, Math.min(middle, clientWidth - card.offsetWidth - 12))}px`;
    const below = box.bottom + GAP;
    const fits = below + card.offsetHeight <= innerHeight;
    card.style.top = `${fits ? below : Math.max(12, box.top - GAP - card.offsetHeight)}px`;
  }

  function show(number) {
    at = number;
    const { tourText, title: heading, text } = steps[at].dataset;
    const last = at === steps.length - 1;
    const count = tour.querySelector('.tourcount');
    count.textContent = count.dataset.count.replace('{n}', at + 1).replace('{count}', steps.length);
    title.textContent = heading;
    document.getElementById('tour-text').textContent = text;
    for (const part of tour.querySelectorAll('[data-only]')) part.hidden = part.dataset.only !== tourText;
    skip.hidden = last;
    back.hidden = at === 0;
    next.textContent = last ? next.dataset.done : next.dataset.next;
    place();
    title.focus({ preventScroll: true });
  }

  const seen = () => window.ui.api('/api/onboarding/tour', { method: 'POST', keepalive: true })
    .catch(() => { /* the tour opens once more next time */ });

  tour.addEventListener('click', (event) => {
    if (event.target.closest('a')) seen();
    const step = event.target.closest('[data-tour-step]');
    if (!step) return;
    const number = at + Number(step.dataset.tourStep);
    if (number < steps.length) show(number);
    else tour.close();
  });
  tour.addEventListener('close', () => {
    seen();
    const address = new URL(location.href);
    if (!address.searchParams.has('tour')) return;
    address.searchParams.delete('tour'); // loading the page again must not start it again
    history.replaceState(history.state, '', address);
  });
  addEventListener('resize', () => { if (tour.open) place(); });

  if (!('start' in tour.dataset) || document.querySelector('dialog[open]')) return;
  steps = [...tour.querySelectorAll('[data-tour-text]')].filter(target);
  if (!steps.length) return;
  scrollTo({ top: 0 });
  tour.showModal();
  show(0);
})();
