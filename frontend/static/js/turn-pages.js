// Turn, mirror, crop, move and leave out pages (components/turn_pages.html). The browser only shows the changes on top of
// the pages as they came in. The server makes them and runs the whole processing again.
(() => {
  const dialog = document.getElementById('turn-pages');
  if (!dialog) return;
  const part = name => dialog.querySelector(`[data-turn-${name}]`);
  const list = part('list');
  const save = part('save');
  const error = part('error');
  const emptyPages = part('empty').querySelector('span').textContent;
  const url = `/api/files/${dialog.dataset.file}`;
  const INTERVAL = 5000;
  const BUDGET = 10 * 60 * 1000;
  let state; // what the server said when the dialog was opened
  let pages = []; // in their order: { page, turn, mirror, crop, out, item }; crop counts on the page as it came in
  let before = '';
  let saved = false;

  async function call(address, options = {}) {
    const headers = { 'Content-Type': 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]');
    if (token && token.content) headers['X-CSRF-Token'] = token.content;
    const response = await fetch(address, { cache: 'no-store', headers, ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : dialog.dataset.failed);
    return data;
  }

  const message = problem => (problem instanceof TypeError ? dialog.dataset.failed : problem.message);
  const right = angle => ((angle % 360) + 360) % 360; // an angle may pass 360, so the picture never spins back

  /** What is sent. A document whose original has no pages of its own can only be turned, from how it stands now. */
  function chosen() {
    if (!state.full) {
      return { turns: Object.fromEntries(pages.map(one => [one.page, right(one.turn)]).filter(([, angle]) => angle)) };
    }
    return {
      pages: pages.filter(one => !one.out).map(({ page, turn, mirror, crop }) => ({ page, turn: right(turn), mirror, crop })),
      as_scanned: part('scanned').querySelector('input').checked,
      state: state.state,
    };
  }

  function draw() {
    const kept = pages.filter(one => !one.out);
    for (const one of pages) {
      const { item, crop } = one;
      const picture = item.querySelector('img');
      if (picture) {
        picture.style.transform = `rotate(${one.turn}deg) scaleX(${one.mirror ? -1 : 1})`;
        picture.style.clipPath = crop
          ? `inset(${[crop[1], 1 - crop[2], 1 - crop[3], crop[0]].map(edge => `${edge * 100}%`).join(' ')})`
          : '';
      }
      item.classList.toggle('out', one.out);
      for (const button of item.querySelectorAll('.turn-icon')) button.disabled = one.out;
      const leave = item.querySelector('[data-do="leave"]');
      leave.textContent = one.out ? dialog.dataset.bringBack : dialog.dataset.leaveOut;
      leave.setAttribute('aria-label', `${one.label}: ${leave.textContent}`);
      leave.disabled = !one.out && kept.length === 1;
    }
    pages[0].item.querySelector('[data-do="earlier"]').disabled = true;
    pages.at(-1).item.querySelector('[data-do="later"]').disabled = true;
    const empty = pages.filter(one => !one.out && state.empty.includes(one.page));
    part('empty').hidden = !state.full || !empty.length || empty.length === kept.length;
    part('empty').querySelector('span').textContent = emptyPages.replace(
      '{pages}',
      empty.map(one => one.page).join(', '),
    );
    save.disabled = JSON.stringify(chosen()) === before;
  }

  function say(text) {
    part('said').textContent = text;
  }

  /** Put a page at another place. The focus stays on *button* when it was the one that did it. */
  function move(one, place, button) {
    pages.splice(pages.indexOf(one), 1);
    pages.splice(place, 0, one);
    list.insertBefore(one.item, pages[place + 1]?.item ?? null);
    draw();
    if (button) (button.disabled ? one.item.querySelector('[data-do="leave"]') : button).focus();
    say(dialog.dataset.moved.replace('{n}', one.page).replace('{place}', place + 1).replace('{total}', pages.length));
  }

  function act(one, button) {
    const place = pages.indexOf(one);
    const what = button.dataset.do;
    if (button.dataset.angle) one.turn += button.dataset.angle === '270' ? -90 : 90;
    else if (what === 'mirror') {
      // The page is mirrored as the person sees it, but noted as mirrored first and turned afterwards.
      one.mirror = !one.mirror;
      one.turn = -one.turn;
    } else if (what === 'leave') one.out = !one.out;
    else if (what === 'crop') return crop.open(one, button);
    else return move(one, place + (what === 'earlier' ? -1 : 1), button);
    draw();
  }

  const pictureOf = (one, width) =>
    state.full
      ? `${url}/page-turns/pages/${one.page}/picture?width=${width}`
      : `${url}/pages/${one.page}/thumbnail?width=${width}`;

  function show() {
    const template = dialog.querySelector('template');
    const kept = state.arrangement.map(one => ({ ...one, out: false }));
    // Pages that were left out earlier stand where they were, so they can come back.
    for (let page = 1; page <= state.pages; page++) {
      if (kept.some(one => one.page === page)) continue;
      const after = kept.findIndex(one => one.page === page - 1);
      kept.splice(after + 1, 0, { page, turn: 0, mirror: false, crop: null, out: true });
    }
    pages = kept.map(one => (state.full ? one : { ...one, turn: 0 }));
    list.classList.toggle('single', pages.length === 1);
    part('all').hidden = pages.length === 1;
    part('scanned').hidden = !state.full;
    part('scanned').querySelector('input').checked = state.as_scanned;
    let dragged = null;
    for (const one of pages) {
      const copy = template.content.cloneNode(true);
      const item = (one.item = copy.querySelector('li'));
      const picture = copy.querySelector('img');
      one.label = dialog.dataset.page.replace('{n}', one.page);
      picture.alt = one.label;
      picture.addEventListener('error', () => picture.replaceWith(dialog.dataset.noPicture), { once: true });
      picture.src = pictureOf(one, pages.length === 1 ? 900 : 400);
      item.querySelector('[data-turn-label]').textContent = one.label;
      item.querySelector('[data-more]').hidden = item.querySelector('[data-do="leave"]').hidden = !state.full;
      item.querySelector('[data-do="crop"]').hidden = !state.can_crop;
      for (const name of ['earlier', 'later']) item.querySelector(`[data-do="${name}"]`).hidden = pages.length === 1;
      if (pages.length === 1) item.querySelector('[data-do="leave"]').hidden = true;
      for (const button of item.querySelectorAll('button')) {
        button.setAttribute('aria-label', `${one.label}: ${button.getAttribute('aria-label')}`);
        button.addEventListener('click', () => act(one, button));
      }
      item.draggable = state.full && pages.length > 1;
      item.addEventListener('dragstart', event => {
        dragged = one;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', one.label);
      });
      item.addEventListener('dragend', () => (dragged = null));
      item.addEventListener('dragover', event => dragged && event.preventDefault());
      item.addEventListener('drop', event => {
        event.preventDefault();
        if (dragged && dragged !== one) move(dragged, pages.indexOf(one));
      });
      list.append(copy);
    }
    before = JSON.stringify(chosen());
    draw();
  }

  /** Choose what stays visible of one page. The edges count on the page as the person sees it. */
  const crop = (() => {
    const panel = part('crop');
    const canvas = panel.querySelector('canvas');
    const box = panel.querySelector('.turn-box');
    const sliders = [...panel.querySelectorAll('input')];
    const LEAST = 10; // percent; the server refuses less
    let one = null;
    let opener = null;
    let edges = [0, 0, 100, 100]; // left, top, right, bottom in percent

    const quarter = ([left, top, right_, bottom]) => [1 - bottom, left, 1 - top, right_];
    const flip = ([left, top, right_, bottom]) => [1 - right_, top, 1 - left, bottom];
    const times = (count, area) => (count ? times(count - 1, quarter(area)) : area);
    const seen = (area, page) => times(right(page.turn) / 90, page.mirror ? flip(area) : area);
    const received = (area, page) => {
      const back = times((4 - right(page.turn) / 90) % 4, area);
      return page.mirror ? flip(back) : back;
    };

    function set(edge, value) {
      const low = edge < 2 ? 0 : edges[edge - 2] + LEAST;
      const high = edge < 2 ? edges[edge + 2] - LEAST : 100;
      edges[edge] = Math.min(high, Math.max(low, Math.round(value)));
    }

    function draw_() {
      const [left, top, right_, bottom] = edges;
      Object.assign(box.style, { left: `${left}%`, top: `${top}%`, right: `${100 - right_}%`, bottom: `${100 - bottom}%` });
      sliders.forEach((slider, edge) => {
        slider.value = edge < 2 ? edges[edge] : 100 - edges[edge];
      });
    }

    function close(area) {
      if (area) {
        const whole = area.every((edge, index) => edge === (index < 2 ? 0 : 1));
        one.crop = whole ? null : received(area, one).map(edge => Math.round(edge * 10000) / 10000);
      }
      panel.hidden = true;
      part('choose').hidden = save.hidden = false;
      draw();
      opener.focus();
    }

    sliders.forEach((slider, edge) =>
      slider.addEventListener('input', () => {
        set(edge, edge < 2 ? Number(slider.value) : 100 - Number(slider.value));
        draw_();
      }),
    );
    for (const corner of box.children) {
      const [across, down] = corner.dataset.corner.split(' ').map(Number);
      corner.addEventListener('pointerdown', event => {
        event.preventDefault();
        corner.setPointerCapture(event.pointerId);
      });
      corner.addEventListener('pointermove', event => {
        if (!corner.hasPointerCapture(event.pointerId)) return;
        const area = canvas.getBoundingClientRect();
        set(across, ((event.clientX - area.left) / area.width) * 100);
        set(down, ((event.clientY - area.top) / area.height) * 100);
        draw_();
      });
    }
    panel.querySelector('[data-crop="cancel"]').addEventListener('click', () => close());
    panel.querySelector('[data-crop="whole"]').addEventListener('click', () => close([0, 0, 1, 1]));
    panel.querySelector('[data-crop="done"]').addEventListener('click', () => close(edges.map(edge => edge / 100)));

    return {
      open(page, button) {
        [one, opener] = [page, button];
        edges = seen(one.crop || [0, 0, 1, 1], one).map(edge => Math.round(edge * 100));
        const picture = new Image();
        canvas.width = canvas.height = 0;
        picture.addEventListener('load', () => {
          const lies = right(page.turn) % 180 !== 0;
          canvas.width = lies ? picture.height : picture.width;
          canvas.height = lies ? picture.width : picture.height;
          const context = canvas.getContext('2d');
          context.translate(canvas.width / 2, canvas.height / 2);
          context.rotate((right(page.turn) * Math.PI) / 180);
          context.scale(page.mirror ? -1 : 1, 1);
          context.drawImage(picture, -picture.width / 2, -picture.height / 2);
        });
        picture.src = pictureOf(page, 900);
        panel.querySelector('h3').textContent = button.getAttribute('aria-label');
        part('choose').hidden = save.hidden = true;
        panel.hidden = false;
        draw_();
        panel.querySelector('h3').focus();
      },
    };
  })();

  async function open() {
    pages = [];
    list.replaceChildren();
    say('');
    part('crop').hidden = part('empty').hidden = part('scanned').hidden = true;
    part('choose').hidden = save.hidden = false;
    part('all').hidden = true;
    error.textContent = '';
    save.disabled = true;
    dialog.showModal();
    try {
      state = await call(`${url}/page-turns`);
      list.replaceChildren(); // the dialog may have been closed and opened again meanwhile
      show();
    } catch (problem) {
      error.textContent = message(problem);
    }
  }

  function watch(taskId) {
    const end = Date.now() + BUDGET;
    let started = false;
    const poll = async () => {
      try {
        const data = await call(url);
        const state = data.processing_status.status;
        if (state === 'pending' || state === 'processing') started = true;
        else if (started || data.logs.some(log => log.task_id === taskId)) return window.location.reload();
      } catch {
        // A short loss of connection does not stop the processing.
      }
      if (Date.now() < end) setTimeout(poll, INTERVAL);
      else part('running').textContent = dialog.dataset.late;
    };
    setTimeout(poll, INTERVAL);
  }

  document.addEventListener('click', event => {
    if (event.target.closest('[data-turn-pages]')) open();
  });
  part('close').addEventListener('click', () => dialog.close());
  part('all').addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button) for (const one of pages.filter(page => !page.out)) act(one, button);
  });
  part('empty').querySelector('button').addEventListener('click', () => {
    for (const one of pages) one.out ||= state.empty.includes(one.page);
    draw();
    list.querySelector('button:not(:disabled)').focus();
  });
  part('scanned').addEventListener('change', draw);
  // The page behind the dialog is out of date once the processing has started.
  dialog.addEventListener('close', () => saved && window.location.reload());
  save.addEventListener('click', async () => {
    save.disabled = true;
    error.textContent = '';
    dialog.inert = true; // a click now would not be part of what is being sent
    try {
      const result = await call(`${url}/page-turns`, { method: 'POST', body: JSON.stringify(chosen()) });
      saved = true;
      part('choose').hidden = save.hidden = true;
      part('running').hidden = false;
      watch(result.task_id);
    } catch (problem) {
      error.textContent = message(problem);
      save.disabled = false;
    } finally {
      dialog.inert = false;
      if (saved) part('running').focus();
    }
  });
})();
