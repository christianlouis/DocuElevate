// Suggestions from the address book while a name is typed (#2063). An input with data-suggest gets a list below it.
// Picking an entry fills the fields around it that carry data-address="name", "extra", "street", "zip", "city", "country".
(function () {
  'use strict';

  let count = 0;

  function attach(input) {
    const form = input.closest('form');
    const list = document.createElement('ul');
    const said = document.createElement('span');
    let found = [];
    let active = -1;
    let timer = 0;
    let asked = 0;

    count += 1;
    list.id = `address-list-${count}`;
    list.className = 'address-list';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', input.dataset.suggest);
    list.hidden = true;
    said.className = 'sr-only';
    said.setAttribute('role', 'status');
    const place = input.closest('label') || input;
    place.after(list, said);
    for (const [name, value] of Object.entries({
      role: 'combobox', 'aria-autocomplete': 'list', 'aria-expanded': 'false', 'aria-controls': list.id,
    })) input.setAttribute(name, value);

    function close() {
      clearTimeout(timer);
      asked += 1; // an answer still on its way is no longer wanted
      list.hidden = true;
      active = -1;
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
      said.textContent = '';
    }

    function mark(index) {
      active = (index + found.length) % found.length;
      [...list.children].forEach((item, i) => item.setAttribute('aria-selected', String(i === active)));
      input.setAttribute('aria-activedescendant', list.children[active].id);
      list.children[active].scrollIntoView({ block: 'nearest' });
    }

    function pick(entry) {
      close();
      for (const field of form.querySelectorAll('[data-address]')) {
        field.value = entry.address[field.dataset.address] || '';
        field.dispatchEvent(new Event('input', { bubbles: true })); // for whoever keeps the value
      }
      close(); // the events above ask for new suggestions
      input.focus();
    }

    function source(entry) {
      if (entry.source !== 'letter' || !entry.letter_day) return input.dataset.own;
      const day = new Date(`${entry.letter_day}T12:00:00`);
      const text = new Intl.DateTimeFormat(document.documentElement.lang || undefined, { dateStyle: 'medium' }).format(day);
      return input.dataset.letter.replace('{date}', () => text);
    }

    function show(entries) {
      found = entries;
      if (!entries.length) {
        close();
        return;
      }
      list.replaceChildren(...entries.map((entry, index) => {
        const item = document.createElement('li');
        const { name, street, zip, city } = entry.address;
        item.id = `${list.id}-${index}`;
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', 'false');
        for (const [tag, text] of [['strong', name], ['span', `${street}, ${`${zip} ${city}`.trim()}`], ['small', source(entry)]]) {
          const part = document.createElement(tag);
          part.textContent = text;
          item.append(part);
        }
        item.addEventListener('pointerdown', (event) => event.preventDefault()); // the field keeps the focus
        item.addEventListener('click', () => pick(entry));
        return item;
      }));
      active = -1;
      list.hidden = false;
      input.setAttribute('aria-expanded', 'true');
      input.removeAttribute('aria-activedescendant');
      said.textContent = input.dataset.count.replace('{count}', entries.length);
    }

    async function ask() {
      asked += 1;
      const mine = asked;
      try {
        const response = await fetch(`/api/letters/addresses/suggest?q=${encodeURIComponent(input.value.trim())}`, {
          credentials: 'same-origin', headers: { Accept: 'application/json' },
        });
        const entries = response.ok ? await response.json() : [];
        if (mine === asked) show(entries);
      } catch {
        if (mine === asked) close(); // typing by hand always works
      }
    }

    input.addEventListener('input', () => {
      clearTimeout(timer);
      if (input.value.trim().length < 2) close();
      else timer = setTimeout(ask, 200);
    });
    input.addEventListener('keydown', (event) => {
      if (list.hidden) return;
      if (event.key === 'ArrowDown') mark(active + 1);
      else if (event.key === 'ArrowUp') mark(active < 0 ? found.length - 1 : active - 1);
      else if (event.key === 'Enter' && active >= 0) pick(found[active]);
      else if (event.key === 'Escape') close();
      else return;
      event.preventDefault();
      event.stopPropagation(); // Escape closes the list, not the dialog around it
    });
    input.addEventListener('blur', close);
  }

  const start = (root) => root.querySelectorAll('input[data-suggest]:not([role])').forEach(attach);
  document.addEventListener('focusin', (event) => {
    if (event.target.matches('input[data-suggest]:not([role])')) attach(event.target); // also in parts loaded later
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => start(document));
  else start(document);
})();
