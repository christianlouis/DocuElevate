// Two versions of one document on a decision card (components/duplicate_versions.html): both are turned together, and one
// button follows the recommendation on every card of the block. Each answer can be taken back like any other.
(function () {
  'use strict';

  const page = document.getElementById('decisions');
  if (!page) return;

  const address = (link, number) => `/api/files/${Number(link.dataset.view)}/pages/${number}/thumbnail?width=800`;

  /** Show page *number* of one version; resolves to whether it has one. */
  function draw(link, number) {
    return new Promise((resolve) => {
      const picture = new Image();
      const done = (there) => {
        link.querySelector('img').hidden = !there;
        link.querySelector('.version-none').hidden = there;
        if (there) link.querySelector('img').src = picture.src;
        link.dataset.viewPage = there ? number : 1;
        resolve(there);
      };
      picture.addEventListener('load', () => done(true));
      picture.addEventListener('error', () => done(false));
      picture.src = address(link, number);
    });
  }

  const exists = (link, number) => new Promise((resolve) => {
    const picture = new Image();
    picture.addEventListener('load', () => resolve(true));
    picture.addEventListener('error', () => resolve(false));
    picture.src = address(link, number);
  });

  async function turn(versions, number) {
    const links = [...versions.querySelectorAll('.version-page')];
    const bar = versions.querySelector('.versions-turn');
    const [back, next] = bar.querySelectorAll('button');
    versions.dataset.page = number;
    back.disabled = next.disabled = true;
    await Promise.all(links.map((link) => draw(link, number)));
    const words = bar.querySelector('span');
    words.textContent = words.dataset.text.replace('{n}', number);
    back.disabled = number === 1;
    next.disabled = !(await Promise.all(links.map((link) => exists(link, number + 1)))).some(Boolean);
    bar.hidden = number === 1 && next.disabled;
  }

  page.addEventListener('click', (event) => {
    const button = event.target.closest('[data-turn]');
    const versions = button?.closest('[data-versions]');
    if (versions) turn(versions, Number(versions.dataset.page || 1) + Number(button.dataset.turn));
  });

  // Only cards that come into sight ask for their pages.
  const watch = new IntersectionObserver((entries) => {
    entries.filter((entry) => entry.isIntersecting).forEach((entry) => {
      watch.unobserve(entry.target);
      turn(entry.target, 1);
    });
  }, { rootMargin: '300px' });

  const all = document.getElementById('decisions-all');
  const recommended = () => [...page.querySelectorAll('.decision:not(.is-settled) .decision-option.is-best[data-answer]')];

  function refresh() {
    page.querySelectorAll('[data-versions]:not([data-seen])').forEach((versions) => {
      versions.dataset.seen = '';
      watch.observe(versions);
    });
    if (!all) return;
    const count = recommended().length;
    all.hidden = count < 2;
    const words = all.dataset.text.replace('{count}', count);
    const button = all.querySelector('button');
    if (button.textContent !== words) button.textContent = words; // the observer below sees this change as well
  }

  all?.querySelector('button').addEventListener('click', () => recommended().forEach((button) => button.click()));
  new MutationObserver(refresh).observe(page, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
  refresh();
})();
