// Own letters (#1943): start a draft, change it, and file it. Every change is saved at once; the server writes the text.
(function () {
  'use strict';

  const { ui } = window;
  const data = document.getElementById('reply-data')?.dataset;
  const path = data && `/api/reply-drafts/${Number(data.draft)}`;
  let busy = false;
  let refreshing = Promise.resolve();
  const auto = document.querySelector('form[data-auto]');
  let timer = 0;
  let changed = false;
  let saving = null;

  function complain(error) {
    const text = error.status === 409 && typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
    const place = document.getElementById('reply-wrong');
    if (place && !document.querySelector('dialog[open]')) place.textContent = text;
    else ui.notice(text);
  }

  /** Run one step at a time. A refusal of the server carries a text for the person. */
  async function run(step) {
    if (busy) return;
    busy = true;
    try {
      await refreshing;
      await saving?.catch(() => {}); // an automatic save under way; what it could not store is stored with the next one
      await step();
    } catch (error) {
      complain(error);
    } finally {
      busy = false;
    }
  }

  async function refresh() {
    const response = await fetch(location.href, { credentials: 'same-origin' });
    if (!response.ok) throw new Error('refresh');
    const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
    const parts = [...document.querySelectorAll('[data-fresh]')].map((part) => {
      const other = fresh.getElementById(part.id);
      return [part, other ? [...document.importNode(other, true).childNodes] : null];
    });
    // The old pages stay until the new ones are drawn, so nothing flickers while somebody types.
    const images = parts.flatMap(([, nodes]) => nodes || []).filter((node) => node.nodeName === 'IMG');
    await Promise.all(images.map((image) => image.decode().catch(() => {})));
    parts.forEach(([part, nodes]) => {
      if (!nodes || part.closest('dialog[open]')) return; // the person may already be typing there
      // What is the same stays, so that a click under way does not lose its button.
      if (nodes.length !== part.childNodes.length || nodes.some((node, i) => !node.isEqualNode(part.childNodes[i]))) {
        part.replaceChildren(...nodes);
      }
    });
    document.title = fresh.title;
    showPrice();
  }

  /** Put the price beside the number of pages. It is asked for once per number, and left out when nobody answers. */
  const prices = new Map();
  async function showPrice() {
    const total = document.getElementById('reply-total');
    if (!total?.dataset.price) return;
    const key = `${total.dataset.pages} ${total.dataset.abroad ? 'abroad' : ''}`;
    if (!prices.has(key)) prices.set(key, ui.api(`${path}/price`).catch(() => null));
    const answer = await prices.get(key);
    if (!answer) {
      prices.delete(key);
      return;
    }
    const now = document.getElementById('reply-total'); // the page may have been drawn anew
    if (!now || `${now.dataset.pages} ${now.dataset.abroad ? 'abroad' : ''}` !== key || now.querySelector('span')) return;
    const money = new Intl.NumberFormat(document.documentElement.lang || undefined, { style: 'currency', currency: 'EUR' });
    const text = document.createElement('span');
    text.textContent = ` · ${now.dataset.price.replace('{price}', () => money.format(answer.price_cents / 100))}`;
    now.append(text);
  }

  const save = (body) => run(async () => {
    if (body.undo) await store();
    await ui.api(path, { method: 'PATCH', body });
    if (auto && body.undo) {
      location.reload();
      return;
    }
    document.querySelector('dialog[open]')?.close();
    // Not awaited: the next dialog can be saved meanwhile, its step waits for this.
    refreshing = refresh().then(() => ui.notice(data.saved), () => ui.notice(document.body.dataset.error));
  });

  /** The documents behind the letter as they stand on the page. */
  const enclosures = () => [...document.querySelectorAll('[data-enclosure]')].map((row) => {
    const title = row.querySelector('input').value.trim();
    return { file_id: Number(row.dataset.enclosure), ...(title && { title }) };
  });

  /** Store them in a new order, and give the keyboard back to where it was. */
  function keepEnclosures(list, focus) {
    save({ enclosures: list }).then(() => refreshing).then(() => {
      const place = document.getElementById('reply-enclosures');
      (place?.querySelector(focus) || place?.querySelector('[data-open]'))?.focus();
    });
  }

  // The documents that the letter asks for, see next/_asked.html.
  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-asked-read], [data-asked-take]');
    if (!button) return;
    const place = button.closest('[data-asked]');
    if ('askedTake' in button.dataset) {
      const list = enclosures();
      const ticked = [...place.querySelectorAll('input:checked:not(:disabled)')].map((box) => Number(box.value));
      const more = [...new Set(ticked)].filter((id) => !list.some((one) => one.file_id === id));
      if (more.length) keepEnclosures([...list, ...more.map((id) => ({ file_id: id }))], '[data-open]');
      return;
    }
    run(async () => {
      button.disabled = true;
      place.querySelector('[data-busy]').hidden = false;
      try {
        await ui.api(`${path}/asked${button.dataset.askedRead ? '?again=true' : ''}`, { method: 'POST' });
        await refresh();
      } finally {
        button.disabled = false;
        place.querySelector('[data-busy]').hidden = true;
      }
    });
  });

  document.addEventListener('letterpicked', (event) => {
    const list = enclosures();
    const { file_id: id } = event.detail;
    if (!list.some((one) => one.file_id === id)) keepEnclosures([...list, { file_id: id }], '[data-open]');
  });
  document.addEventListener('change', (event) => {
    if (event.target.closest('[data-enclosure]')) save({ enclosures: enclosures() });
  });
  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-enclosure-up], [data-enclosure-remove]');
    if (!button) return;
    const list = enclosures();
    const at = [...document.querySelectorAll('[data-enclosure]')].indexOf(button.closest('[data-enclosure]'));
    const [one] = list.splice(at, 1);
    if ('enclosureUp' in button.dataset) list.splice(at - 1, 0, one);
    keepEnclosures(list, `[data-enclosure="${'enclosureUp' in button.dataset ? one.file_id : list[at]?.file_id}"] button`);
  });
  if (data) showPrice();

  /** What stands in the form of a free letter. `recipient.name` becomes a field of `recipient`. */
  function typed() {
    const body = { recipient: {} };
    for (const [name, value] of new FormData(auto)) {
      const [group, field] = name.split('.');
      if (field) body[group][field] = value;
      else body[name] = value;
    }
    if (!body.closing.trim()) delete body.closing;
    return body;
  }

  /** Save what was typed, one request after the other. Resolves once the last change is stored. */
  function store() {
    clearTimeout(timer);
    if (!auto || (!changed && !saving)) return Promise.resolve(); // else the empty run below would stay in `saving`
    saving ||= (async () => {
      try {
        while (changed) {
          changed = false;
          try {
            await ui.api(path, { method: 'PATCH', body: typed() });
          } catch (error) {
            changed = true;
            throw error;
          }
          document.getElementById('reply-wrong').textContent = '';
          await refresh();
        }
      } finally {
        saving = null;
      }
    })();
    return saving;
  }

  /** Save a moment after the last key. While another step runs, wait for it: both would change the same draft. */
  function later() {
    clearTimeout(timer);
    timer = setTimeout(() => (busy ? later() : store().catch(complain)), 700);
  }

  auto?.addEventListener('input', () => {
    changed = true;
    later();
  });
  auto?.addEventListener('submit', (event) => event.preventDefault());
  window.addEventListener('pagehide', () => {
    if (auto && changed) ui.api(path, { method: 'PATCH', body: typed(), keepalive: true }).catch(() => {});
  });

  /** Let the AI write. It takes a while, so the dialog stays open and says so; a refusal appears there too. */
  const ask = (form, body) => run(async () => {
    const button = form.querySelector('button');
    const wait = form.querySelector('[data-busy]');
    const wrong = document.getElementById('ask-wrong');
    button.disabled = true;
    wait.hidden = false;
    wrong.textContent = '';
    try {
      await store();
      await ui.api(`${path}/write`, { method: 'POST', body });
      if (auto) {
        location.reload(); // subject, text and closing are fields of the form, which a refresh leaves alone
        return;
      }
      form.closest('dialog').close();
      await refresh();
    } catch (error) {
      if (!form.isConnected || !form.closest('dialog').open) throw error;
      wrong.textContent = typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
    } finally {
      button.disabled = false;
      wait.hidden = true;
    }
  });

  /** Keep, use or remove an own text. A refusal appears in the dialog. */
  const texts = (step) => run(async () => {
    const wrong = document.getElementById('texts-wrong');
    wrong.textContent = '';
    try {
      await store();
      await step();
    } catch (error) {
      wrong.textContent = typeof error.detail === 'string' ? error.detail : document.body.dataset.error;
    }
  });

  document.addEventListener('submit', (event) => {
    if (!('textKeep' in event.target.dataset)) return;
    event.preventDefault();
    const { name } = Object.fromEntries(new FormData(event.target));
    texts(async () => {
      await ui.api('/api/letters/texts', { method: 'POST', body: { draft_id: Number(data.draft), name } });
      location.reload();
    });
  });

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-text-use], [data-text-remove]');
    if (!button) return;
    const { textUse, textRemove, sure } = button.dataset;
    if (textUse) {
      texts(async () => {
        await ui.api(`/api/letters/texts/${Number(textUse)}/use`, { method: 'POST', body: { draft_id: Number(data.draft) } });
        location.reload();
      });
    } else if (sure) {
      // The second click removes it.
      button.textContent = sure;
      button.removeAttribute('aria-label');
      delete button.dataset.sure;
    } else {
      texts(async () => {
        await ui.api(`/api/letters/texts/${Number(textRemove)}`, { method: 'DELETE' });
        button.closest('.own-text').remove();
      });
    }
  });

  /** Take the address that Google Maps suggested, in the form or on the server. */
  async function takeAddress(recipient, suggestion) {
    if (auto) {
      for (const [name, value] of Object.entries(suggestion)) auto.elements[`recipient.${name}`].value = value;
      changed = true;
      return;
    }
    await ui.api(path, { method: 'PATCH', body: { recipient: { ...recipient, ...suggestion } } });
    await refresh();
  }

  /** File the letter once its address is checked, and go on to sending it when asked to. */
  const fileDraft = (send, first) => run(async () => {
    await first?.();
    await store();
    const recipient = auto ? typed().recipient : JSON.parse(document.querySelector('[data-recipient]')?.dataset.recipient || '{}');
    const fits = await window.addressCheck.passes(recipient, {
      take: (suggestion) => fileDraft(send, () => takeAddress(recipient, suggestion)),
      keep: () => fileDraft(send),
    });
    if (!fits) return;
    const filed = await ui.api(`${path}/file`, { method: 'POST' });
    if (send) location.assign(`/files/${Number(filed.file_id)}/letter`);
    else location.reload();
  });

  document.addEventListener('submit', (event) => {
    const { save: part } = event.target.dataset;
    const waits = 'wait' in event.target.dataset;
    const asks = 'ask' in event.target.dataset;
    if (!part && !waits && !asks) return;
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.target));
    if (part) {
      save(['recipient', 'sender'].includes(part) ? { [part]: values } : values);
      return;
    }
    if (asks) {
      ask(event.target, values);
      return;
    }
    run(async () => {
      await ui.api(`/api/files/${Number(data.filed)}/matter/wait`, { method: 'POST', body: values });
      location.reload();
    });
  });

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-write], [data-set], [data-sender], [data-file-draft], [data-discard]');
    if (!button) return;
    const { write, file, set } = button.dataset;
    if (write) {
      run(async () => {
        const draft = await ui.api('/api/reply-drafts', { method: 'POST', body: file ? { kind: write, file_id: Number(file) } : { kind: write } });
        location.assign(`/reply-drafts/${Number(draft.id)}`);
      });
    } else if (set) save(JSON.parse(set));
    else if (button.dataset.sender) {
      run(async () => {
        await store();
        await ui.api(path, { method: 'PATCH', body: { sender_id: Number(button.dataset.sender) } });
        location.reload(); // closing and signature are fields of the form, which a refresh leaves alone
      });
    }
    else if ('discard' in button.dataset) {
      run(async () => {
        await ui.api(path, { method: 'DELETE' });
        changed = false;
        location.assign(data.back);
      });
    } else {
      fileDraft(button.dataset.fileDraft === 'send');
    }
  });
})();
