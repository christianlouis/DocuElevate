// The document of a decision card, large and over the card (components/decision_cards.html): turn the pages, zoom (page-zoom.js),
// close. The card below stays as it is, with everything typed into it. The picture of a page is the same one the
// thumbnails use, only wider, so nothing has to be downloaded as a whole.
(function () {
  'use strict';

  const page = document.getElementById('decisions');
  const dialog = document.getElementById('decision-viewer');
  if (!page || !dialog?.showModal) return;

  const stage = dialog.querySelector('.decision-stage');
  const image = stage.querySelector('img');
  const by = (name) => dialog.querySelector(`[data-viewer="${name}"]`);
  let shown = null; // { file, number, href }
  let turn = 0; // counts the pages asked for, so that a late answer for another page is ignored

  const address = (number, width) => `/api/files/${shown.file}/pages/${number}/thumbnail?width=${width}`;

  const zoom = window.pageZoom(stage, dialog, () => address(shown.number, 2400));

  // -- pages --------------------------------------------------------------------

  function show(number) {
    const asked = ++turn;
    shown.number = number;
    zoom.reset();
    stage.classList.add('is-loading');
    by('page').textContent = dialog.dataset.page.replace('{n}', number);
    image.alt = by('page').textContent;
    by('back').disabled = number === 1;
    by('next').disabled = true;
    const picture = new Image();
    picture.addEventListener('load', () => {
      if (asked !== turn) return;
      image.src = picture.src;
      stage.classList.remove('is-loading');
      // How many pages there are is not known, so the next one is fetched ahead. That also makes turning quick.
      const following = new Image();
      following.addEventListener('load', () => {
        if (asked !== turn) return;
        by('next').disabled = false;
        by('pages').hidden = false;
      });
      following.src = address(number + 1, 1200);
    });
    // Not everything has a picture; the page of the document shows it in its own way.
    picture.addEventListener('error', () => {
      if (asked === turn) location.assign(shown.href);
    });
    picture.src = address(number, 1200);
  }

  const turnBy = (step) => {
    const button = by(step > 0 ? 'next' : 'back');
    if (!button.disabled) show(shown.number + step);
  };

  function open(link) {
    const { view, viewPage, viewTitle } = link.dataset;
    shown = { file: Number(view), number: 1, href: `/files/${Number(view)}` };
    by('title').textContent = viewTitle || '';
    by('letter').href = shown.href;
    const start = Number(viewPage) || 1;
    by('pages').hidden = start === 1;
    dialog.showModal();
    document.documentElement.style.overflow = 'hidden';
    // "Back" on a phone closes the document instead of leaving the cards.
    history.pushState({ decisionViewer: true }, '');
    show(start);
  }

  // Before the listeners of decision-cards.js on the document: a click that opens the document here is no way out.
  page.addEventListener('click', (event) => {
    const link = event.target.closest('a[data-view]');
    if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    open(link);
  });

  dialog.addEventListener('close', () => {
    turn += 1;
    zoom.reset();
    document.documentElement.style.overflow = '';
    if (history.state?.decisionViewer) history.back();
  });
  window.addEventListener('popstate', () => { if (dialog.open) dialog.close(); });

  dialog.addEventListener('click', (event) => {
    const name = event.target.closest('button')?.dataset.viewer;
    if (name === 'close' || event.target === dialog) dialog.close(); // the dialog itself is only hit beside its box
    else if (name === 'back') turnBy(-1);
    else if (name === 'next') turnBy(1);
  });
  by('letter').addEventListener('click', (event) => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    // The entry for the open document gives way to the page of the letter, so that "back" leads to the cards.
    history.replaceState(null, '');
  });

  // On the document, because a button that has just been disabled loses the focus and with it the keys.
  document.addEventListener('keydown', (event) => {
    if (!dialog.open || !zoom.isWhole() || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === 'ArrowRight') turnBy(1);
    else if (event.key === 'ArrowLeft') turnBy(-1);
  });
})();
