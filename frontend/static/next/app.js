// The new interface (#1750): what every page of its own needs, on top of frame.js. No build step, no dependency.
(function () {
  'use strict';

  const ui = window.ui;
  let failed = false;

  // ── Large view of the pages of a letter (macro `viewer` in next/_ui.html) ──
  const viewed = { file: 0, page: 1, pages: 1 };

  /** Show page `page` of `pages` of a file large, with buttons and arrow keys to turn the pages. */
  function view(file, page, pages) {
    if (page < 1 || page > pages) return;
    Object.assign(viewed, { file, page, pages });
    const dialog = document.getElementById('viewer');
    const image = dialog.querySelector('img');
    const counter = dialog.dataset.counter.replace('{n}', page).replace('{pages}', pages);
    image.removeAttribute('src'); // never show the previous page under the new number
    image.src = `/api/files/${encodeURIComponent(file)}/pages/${page}/thumbnail?width=1000`;
    image.alt = counter;
    dialog.querySelector('[role="status"]').textContent = counter;
    dialog.querySelector('[data-turn="-1"]').disabled = page === 1;
    dialog.querySelector('[data-turn="1"]').disabled = page === pages;
    ui.open('viewer');
  }

  const turn = (step) => view(viewed.file, viewed.page + step, viewed.pages);
  document.getElementById('viewer')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-turn]');
    if (button) turn(Number(button.dataset.turn));
  });
  document.getElementById('viewer')?.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowLeft') turn(-1);
    else if (event.key === 'ArrowRight') turn(1);
  });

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

  Object.assign(ui, { picture, view });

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
