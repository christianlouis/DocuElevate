// Choosing one of the own letters in a dialog (#1937), see next/_letter_picker.html. The choice arrives as the event
// "letterpicked" with the letter in `detail`. A picker with data-event stands in a form: it uses that name and stays open.
(function () {
  'use strict';

  document.querySelectorAll('.picker').forEach((box) => {
    const field = box.querySelector('[data-pick-search]');
    const list = box.querySelector('[data-pick-list]');
    const none = box.querySelector('[data-pick-none]');
    const day = new Intl.DateTimeFormat(document.documentElement.lang, { dateStyle: 'medium', timeZone: 'UTC' });
    let asked = 0;
    let timer;

    function row(letter) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'choice';
      const info = document.createElement('span');
      info.className = 'info';
      const title = document.createElement('strong');
      title.textContent = letter.title;
      const more = document.createElement('span');
      more.textContent = [
        letter.counterparty,
        letter.date && day.format(new Date(`${letter.date}T00:00:00Z`)),
        letter.matter && box.dataset.in.replace('{title}', () => letter.matter.title),
      ].filter(Boolean).join(' · ');
      info.append(title, more);
      button.append(info);
      button.addEventListener('click', () => {
        if (!box.dataset.event) box.closest('dialog').close();
        document.dispatchEvent(new CustomEvent(box.dataset.event || 'letterpicked', { detail: letter }));
      });
      return button;
    }

    async function search() {
      const mine = ++asked;
      try {
        const found = await window.ui.api(`/api/matters/letters?search=${encodeURIComponent(field.value.trim())}`);
        if (mine !== asked) return; // a newer search is running
        const letters = found.letters.filter((letter) => String(letter.file_id) !== box.dataset.not
          && (!letter.matter || String(letter.matter.id) !== box.dataset.notIn));
        list.replaceChildren(...letters.map(row));
        none.hidden = letters.length > 0;
      } catch {
        if (mine === asked) window.ui.notice(document.body.dataset.error);
      }
    }

    field.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(search, 300);
    });
    field.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') event.preventDefault(); // would submit the form around it
    });
    // Somebody may have uploaded a document in another tab meanwhile.
    window.addEventListener('focus', () => box.closest('dialog').open && search());
    document.addEventListener('click', (event) => {
      if (event.target.closest('[data-open]')?.dataset.open === box.closest('dialog').id) search();
    });
  });
})();
