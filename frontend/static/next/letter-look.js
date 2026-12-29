// The gallery for the look of a letter (#2072). reply.js saves what stands in the data-set of the button.
(function () {
  'use strict';

  const { ui } = window;
  const dialog = document.getElementById('look');
  if (!dialog) return; // a filed letter keeps its look
  const keys = ['layout', 'colour', 'font', 'info', 'justify'];
  let base = {}; // the template that was picked, and the name if it is an own one
  let timer = 0;

  const form = () => document.getElementById('look-form');

  /** Contrast of a colour with white paper after WCAG. */
  function contrast(hex) {
    const [r, g, b] = [1, 3, 5].map((at) => {
      const value = parseInt(hex.slice(at, at + 2), 16) / 255;
      return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
    });
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05);
  }

  function chosen() {
    const { layout, colour, own_colour: own, font, info, justify } = form().elements;
    return {
      layout: layout.value,
      colour: colour.value === 'own' ? own.value : colour.value,
      font: font.value,
      info: info.value,
      justify: justify.checked,
    };
  }

  /** The look for the server. An own template that was changed is no longer that template. */
  function look() {
    const now = chosen();
    const same = keys.every((key) => now[key] === base[key]);
    return { template: base.template, ...now, ...(base.name && same ? { name: base.name } : {}) };
  }

  function show() {
    const { colour, own_colour: own } = form().elements;
    document.getElementById('own-colour').hidden = colour.value !== 'own';
    document.getElementById('look-pale').hidden = colour.value !== 'own' || contrast(own.value) >= 4.5;
    document.getElementById('look-use').dataset.set = JSON.stringify({ look: look() });
    clearTimeout(timer);
    timer = setTimeout(() => {
      document.getElementById('look-preview').src = `/api/letters/looks/picture?${new URLSearchParams(chosen())}`;
    }, 200);
  }

  function fill(from) {
    base = from;
    const fields = form().elements;
    const own = from.colour.startsWith('#');
    fields.layout.value = from.layout;
    fields.colour.value = own ? 'own' : from.colour;
    fields.own_colour.value = own ? from.colour : fields.colour.selectedOptions[0].dataset.value;
    fields.font.value = from.font;
    fields.info.value = from.info;
    fields.justify.checked = from.justify;
    show();
  }

  document.addEventListener('click', async (event) => {
    if (event.target.closest('[data-open="look"]')) {
      fill(JSON.parse(form().dataset.now));
      return;
    }
    const mood = event.target.closest('button[data-mood]');
    if (mood) {
      form().querySelectorAll('button[data-mood]').forEach((one) => one.setAttribute('aria-pressed', String(one === mood)));
      form().querySelectorAll('.look-card').forEach((card) => {
        card.hidden = mood.dataset.mood !== 'all' && card.dataset.mood !== mood.dataset.mood;
      });
      return;
    }
    const remove = event.target.closest('[data-remove-look]');
    if (!remove) return;
    remove.disabled = true;
    try {
      await ui.api(`/api/letters/looks/${Number(remove.dataset.removeLook)}`, { method: 'DELETE' });
      remove.closest('.look-card').remove();
    } catch {
      remove.disabled = false;
      ui.notice(document.body.dataset.error);
    }
  });

  dialog.addEventListener('input', (event) => {
    if (event.target.form !== form()) return;
    if (event.target.name === 'card') fill(JSON.parse(event.target.dataset.look));
    else {
      form().querySelectorAll('[name="card"]').forEach((card) => { card.checked = false; });
      if (event.target.name === 'colour' && event.target.value !== 'own') {
        form().elements.own_colour.value = event.target.selectedOptions[0].dataset.value;
      }
      show();
    }
  });

  dialog.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (event.target.id !== 'look-save') return;
    const button = event.target.querySelector('button');
    const name = event.target.elements.name.value.trim();
    if (!name) return;
    button.disabled = true;
    try {
      const own = { ...look(), name };
      await ui.api('/api/letters/looks', { method: 'POST', body: { name, look: own } });
      base = own;
      show();
      document.getElementById('look-use').click(); // the letter takes it at once
    } catch (error) {
      ui.notice(error.status === 409 && typeof error.detail === 'string' ? error.detail : document.body.dataset.error);
    } finally {
      button.disabled = false;
    }
  });
})();
