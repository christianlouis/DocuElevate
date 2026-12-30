// Asks whether existing documents also go to a newly connected storage, and shows how far the copying is.
// Other scripts on the page dispatch "storage-copies": without detail to look again, with { offer: id } to ask again.
(function () {
  const section = document.getElementById('storage-copies');
  if (!section) return;
  const POLL_MS = 15000;
  const list = section.querySelector('[data-cards]');
  const message = document.getElementById('storage-copies-message');
  const template = document.getElementById('storage-copy-card');
  const PRIMARY = 'rounded-md bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50';
  const PLAIN = 'rounded-md border border-gray-300 bg-white px-4 py-2 font-medium text-gray-800 hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50';
  let timer = null;
  let shown = '';

  function build(card) {
    const box = template.content.firstElementChild.cloneNode(true);
    box.dataset.integration = card.integration_id;
    box.querySelector('[data-title]').textContent = card.title;
    card.lines.forEach((line) => {
      const p = document.createElement('p');
      p.textContent = line;
      box.querySelector('[data-lines]').append(p);
    });
    if (card.progress) {
      const bar = box.querySelector('[data-progress]');
      bar.hidden = false;
      bar.max = card.progress.total || 1;
      bar.value = card.progress.done;
      bar.setAttribute('aria-label', card.title);
    }
    const tribe = box.querySelector('[data-tribe]');
    if (card.tribe) {
      tribe.hidden = false;
      tribe.querySelector('[data-label]').textContent = card.tribe.label;
      tribe.querySelector('input').checked = card.tribe.checked;
    } else {
      tribe.remove(); // its flex class would win over the hidden attribute
    }
    card.buttons.forEach((item, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = index === 0 ? PRIMARY : PLAIN;
      button.dataset.action = item.action;
      button.textContent = item.label;
      box.querySelector('[data-buttons]').append(button);
    });
    return box;
  }

  function show(cards, text) {
    message.textContent = text || '';
    section.hidden = !cards.length && !text;
    const state = JSON.stringify(cards);
    if (state !== shown) { // an unchanged question keeps its tick and the focus
      shown = state;
      list.replaceChildren(...cards.map(build));
    }
    clearTimeout(timer);
    if (cards.some((card) => card.state === 'running')) timer = setTimeout(load, POLL_MS);
  }

  async function load() {
    try {
      const response = await fetch('/api/storage-copies');
      if (response.ok) show(await response.json());
    } catch (error) {
      timer = setTimeout(load, POLL_MS);
    }
  }

  async function act(id, body) {
    const csrf = document.querySelector('meta[name="csrf-token"]');
    try {
      const response = await fetch(`/api/storage-copies/${id}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf ? csrf.content : '' },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      show(data.cards, data.message);
      const card = list.querySelector(`[data-integration="${Number(id)}"]`);
      if (card) card.focus();
    } catch (error) {
      section.hidden = false;
      message.textContent = section.dataset.error;
      list.querySelectorAll('button').forEach((button) => { button.disabled = false; });
    }
  }

  list.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const card = button.closest('[data-integration]');
    const tick = card.querySelector('[data-tribe] input');
    const body = { action: button.dataset.action };
    if (body.action === 'start' && tick) body.tribe = tick.checked;
    card.querySelectorAll('button').forEach((item) => { item.disabled = true; });
    act(card.dataset.integration, body);
  });
  window.addEventListener('storage-copies', (event) => {
    if (event.detail && event.detail.offer) {
      act(event.detail.offer, { action: 'offer' }).then(() => section.scrollIntoView({ block: 'nearest' }));
    } else {
      load();
    }
  });
  load();
})();
