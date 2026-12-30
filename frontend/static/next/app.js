// The new interface (#1750): what every page of its own needs, on top of frame.js. No build step, no dependency.
(function () {
  'use strict';

  const ui = window.ui;
  let failed = false;

  // ── Large view of the pages of a letter (macro `viewer` in next/_ui.html) ──
  const viewed = { file: 0, page: 1, pages: 1 };
  const viewer = document.getElementById('viewer');
  const address = (width) => `/api/files/${encodeURIComponent(viewed.file)}/pages/${viewed.page}/thumbnail?width=${width}`;
  const zoom = viewer && window.pageZoom(viewer.querySelector('.large'), viewer, () => address(2400));

  /** Show page `page` of `pages` of a file large, with buttons and arrow keys to turn the pages. */
  function view(file, page, pages) {
    if (page < 1 || page > pages) return;
    Object.assign(viewed, { file, page, pages });
    const image = viewer.querySelector('img');
    const counter = viewer.dataset.counter.replace('{n}', page).replace('{pages}', pages);
    zoom.reset();
    image.src = address(1200);
    image.alt = counter;
    viewer.querySelector('[role="status"]').textContent = counter;
    viewer.querySelector('[data-turn="-1"]').disabled = page === 1;
    viewer.querySelector('[data-turn="1"]').disabled = page === pages;
    viewer.dispatchEvent(new CustomEvent('view', { detail: { page } }));
    ui.open('viewer');
  }

  const turn = (step) => view(viewed.file, viewed.page + step, viewed.pages);
  viewer?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-turn]');
    if (button) turn(Number(button.dataset.turn));
  });
  viewer?.addEventListener('keydown', (event) => {
    if (!zoom.isWhole()) return; // the arrows move around in the page
    if (event.key === 'ArrowLeft') turn(-1);
    else if (event.key === 'ArrowRight') turn(1);
  });

  // ── Answers that wait ──
  // Some steps cannot be fetched back once they are sent. ui.later() sends them only when the time to undo is over:
  // when the strip disappears, with the next answer, or when the person leaves the page.
  const sending = new Set();
  let waiting = null;

  function send(step, keepalive = false) {
    if (waiting === step) waiting = null;
    const run = (async () => {
      try {
        await ui.api(step.path, { method: step.method, body: step.body, keepalive });
      } catch (error) {
        return step.back(error) === true;
      } finally {
        sending.delete(run);
      }
      step.done?.();
      return true;
    })();
    sending.add(run);
    return run;
  }

  /**
   * Say `message` and send the step once it can no longer be taken back.
   *
   * `back` puts the page back. It gets the error when sending failed and nothing after an undo; returning true
   * means that a failure is settled, so that a link the person clicked is followed. `done` runs after sending.
   */
  function later(message, { path, method = 'POST', body, back, done }) {
    const step = { path, method, body, back, done };
    // The strip of the step before goes away here, which sends that one.
    ui.notice(message, {
      undo: async () => { waiting = null; back(); },
      gone: () => { if (waiting === step) send(step); },
    });
    waiting = step;
  }

  // Leaving the page is an answer to "do you want to take it back?". A link waits until the step has arrived, so
  // that the next page already knows it.
  document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.target || (!waiting && !sending.size)) return;
    event.preventDefault();
    if (waiting) send(waiting);
    const arrived = await Promise.all([...sending]);
    if (arrived.every(Boolean)) location.assign(link.href);
  });
  window.addEventListener('pagehide', () => { if (waiting) send(waiting, true); });

  /** Send the answer that still waits, and resolve once everything has arrived. */
  async function settled() {
    if (waiting) send(waiting);
    await Promise.all([...sending]);
  }

  // ── Blocks of ten ──
  // Questions come in blocks that a person can finish, with a bar that says how much is done (macro `progress` in
  // next/_ui.html). Only the number done is kept in the browser, for today, so that a block goes on after a pause.
  const BLOCK = 10;

  /** Return the block `key` of a page whose open questions are counted by the caller. */
  function block(key) {
    const name = `block:${key}`;
    const today = new Date().toDateString();
    let done = 0;
    try {
      const kept = JSON.parse(localStorage.getItem(name));
      if (kept?.day === today && kept.done > 0 && kept.done < BLOCK) done = kept.done;
    } catch { /* no storage: the block starts anew with every visit */ }

    function change(number) {
      done = Math.max(0, number);
      try { localStorage.setItem(name, JSON.stringify({ day: today, done })); } catch { /* see above */ }
    }

    /** How the block stands while `open` questions are left altogether. */
    function state(open) {
      const size = Math.min(BLOCK, done + open);
      const settledNow = Math.min(done, size);
      return { done: settledNow, size, left: size - settledNow, following: Math.min(open, BLOCK) };
    }

    return {
      state,
      add: (number) => change(done + number),
      restart: () => change(0),
      /** Bring the bar `element` up to date and return the state. */
      show(element, open) {
        const now = state(open);
        const { say, last } = element.dataset;
        element.hidden = !now.size;
        element.querySelector('strong').textContent = say.replace('{done}', now.done).replace('{count}', now.size);
        element.querySelector('span').textContent = now.left ? last.replace('{count}', now.left) : '';
        Object.assign(element.querySelector('progress'), { max: now.size || 1, value: now.done });
        return now;
      },
    };
  }

  // A page without a picture keeps its drawn lines.
  function markMissing(image) {
    if (image.tagName === 'IMG') image.closest('.paper')?.classList.add('missing');
  }
  document.addEventListener('error', (event) => markMissing(event.target), true);
  document.querySelectorAll('.paper img').forEach((image) => {
    if (image.complete && !image.naturalWidth && image.currentSrc) markMissing(image);
  });

  // Pictures of pages drawn by a script. Every request holds a database connection on the server, so a large stack
  // loads only what comes into view, and three at a time.
  const queue = [];
  let loading = 0;

  function loadNext() {
    while (loading < 3 && queue.length) {
      const paper = queue.shift();
      if (!paper.isConnected) {
        nearby.observe(paper); // left the page meanwhile: try again when it is back in view
        continue;
      }
      loading += 1;
      const image = paper.querySelector('img');
      const finished = () => { loading -= 1; loadNext(); };
      image.addEventListener('load', finished, { once: true });
      image.addEventListener('error', finished, { once: true });
      image.src = paper.dataset.picture;
    }
  }

  const nearby = new IntersectionObserver((entries) => {
    entries.filter((entry) => entry.isIntersecting).forEach((entry) => {
      nearby.unobserve(entry.target);
      queue.push(entry.target);
    });
    loadNext();
  }, { rootMargin: '300px' });

  /** Put the picture at `url` into an empty `.paper` as soon as that comes near the visible part of the page. */
  function picture(paper, url) {
    const image = document.createElement('img');
    image.alt = '';
    image.decoding = 'async';
    paper.append(image);
    paper.dataset.picture = url;
    nearby.observe(paper);
  }

  Object.assign(ui, { block, later, picture, settled, view });

  // Ready means that this file and the page's own scripts ran without an error. Otherwise the watchdog in
  // next/_rescue.html keeps its panel. Deferred scripts have all run when DOMContentLoaded fires.
  window.addEventListener('error', (event) => {
    const source = event.target?.tagName === 'SCRIPT' ? event.target.src : event.filename;
    if (source && source.startsWith(`${location.origin}/`)) failed = true;
  }, true);
  document.addEventListener('DOMContentLoaded', () => {
    if (!failed) window.uiReady?.();
  });
})();
