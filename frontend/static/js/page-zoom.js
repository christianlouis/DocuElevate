// Zoom for the picture of a page: buttons, double click, two fingers, control and wheel, and moving around with the mouse.
// Used by every large view of a document (decision-viewer.js on the cards, app.js in the new interface).
// The markup is a .page-stage with one <img>, next to a .page-zoom with its buttons (page-zoom.css).
(function () {
  'use strict';

  const MOST = 5; // times the size that fits
  const TAP = 2.5; // what a double click zooms to

  /**
   * Make the picture in *stage* zoom. *sharper* returns the address of a wider picture of the page in sight; it is
   * fetched once somebody zooms in. Call reset() for every new page.
   */
  window.pageZoom = function (stage, controls, sharper) {
    const image = stage.querySelector('img');
    const by = (name) => controls.querySelector(`[data-zoom="${name}"]`);
    const dialog = stage.closest('dialog');
    let zoom = 1;
    let turn = 0; // counts the pages, so that a late picture of another page is ignored
    let sharp = false;

    /** Width of the page when all of it is in sight. */
    function fitting() {
      const { naturalWidth: width, naturalHeight: height } = image;
      return width ? Math.min(stage.clientWidth, (stage.clientHeight * width) / height) : 0;
    }

    /** Zoom to *next* and keep the spot under (x, y) of the window where it is; without a spot, the middle. */
    function to(next, x, y) {
      stage.classList.remove('is-zoomed'); // without scroll bars, which would take room from the fitting size
      const { scrollLeft, scrollTop } = stage;
      const fit = fitting();
      if (!fit) return;
      stage.classList.toggle('is-zoomed', zoom > 1);
      stage.scrollTo(scrollLeft, scrollTop);
      const before = image.getBoundingClientRect();
      const box = stage.getBoundingClientRect();
      const spotX = x ?? box.left + box.width / 2;
      const spotY = y ?? (zoom > 1 ? box.top + box.height / 2 : box.top); // a letter starts at the top
      const acrossX = (spotX - before.left) / (before.width || 1);
      const acrossY = (spotY - before.top) / (before.height || 1);
      zoom = Math.min(Math.max(next, 1), MOST);
      stage.classList.toggle('is-zoomed', zoom > 1);
      image.style.width = `${fit * zoom}px`;
      const after = image.getBoundingClientRect();
      stage.scrollLeft += after.left + acrossX * after.width - spotX;
      stage.scrollTop += after.top + acrossY * after.height - spotY;
      by('level').textContent = `${Math.round(zoom * 100)} %`;
      by('out').disabled = zoom <= 1;
      by('in').disabled = zoom >= MOST;
      if (zoom > 1.2) sharpen();
    }

    function sharpen() {
      if (sharp) return;
      sharp = true;
      const asked = turn;
      const better = new Image();
      better.addEventListener('load', () => { if (asked === turn) image.src = better.src; });
      better.src = sharper();
    }

    /** Another page comes: show it as a whole. */
    function reset() {
      turn += 1;
      sharp = false;
      zoom = 1;
      image.removeAttribute('src'); // never show the previous page under the new number
      image.style.width = '';
      stage.classList.remove('is-zoomed');
      by('level').textContent = '100 %';
      by('out').disabled = true;
      by('in').disabled = true;
    }

    image.addEventListener('load', () => to(zoom));
    new ResizeObserver(() => to(zoom)).observe(stage);

    controls.addEventListener('click', (event) => {
      const name = event.target.closest('button')?.dataset.zoom;
      if (name === 'in') to(zoom * 1.5);
      else if (name === 'out') to(zoom / 1.5);
    });
    // On the document, because a button that has just been disabled loses the focus and with it the keys.
    document.addEventListener('keydown', (event) => {
      if (!dialog?.open || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === '+' || event.key === '=') to(zoom * 1.5);
      else if (event.key === '-') to(zoom / 1.5);
      else if (event.key === '0') to(1);
      else return;
      event.preventDefault();
    });

    stage.addEventListener('dblclick', (event) => to(zoom > 1 ? 1 : TAP, event.clientX, event.clientY));

    // Two fingers on a trackpad arrive as a wheel with the control key; a plain wheel scrolls.
    stage.addEventListener('wheel', (event) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      to(zoom * Math.exp(-event.deltaY / (event.deltaMode ? 10 : 200)), event.clientX, event.clientY);
    }, { passive: false });

    let drag = null;
    stage.addEventListener('pointerdown', (event) => {
      if (event.pointerType !== 'mouse' || event.button || zoom <= 1) return;
      drag = { x: event.clientX, y: event.clientY, left: stage.scrollLeft, top: stage.scrollTop };
      stage.setPointerCapture(event.pointerId);
    });
    stage.addEventListener('pointermove', (event) => {
      if (!drag) return;
      stage.scrollLeft = drag.left - (event.clientX - drag.x);
      stage.scrollTop = drag.top - (event.clientY - drag.y);
    });
    ['pointerup', 'pointercancel'].forEach((name) => stage.addEventListener(name, () => { drag = null; }));

    let pinch = null;
    const spread = ([one, two]) => Math.hypot(one.clientX - two.clientX, one.clientY - two.clientY);
    stage.addEventListener('touchstart', (event) => {
      pinch = event.touches.length === 2 ? { spread: spread(event.touches), zoom } : null;
    }, { passive: true });
    stage.addEventListener('touchmove', (event) => {
      if (!pinch || event.touches.length !== 2) return;
      event.preventDefault();
      const [one, two] = event.touches;
      const middle = [(one.clientX + two.clientX) / 2, (one.clientY + two.clientY) / 2];
      to((pinch.zoom * spread(event.touches)) / pinch.spread, ...middle);
    }, { passive: false });
    stage.addEventListener('touchend', () => { pinch = null; });

    return { reset, isWhole: () => zoom === 1 };
  };
})();
