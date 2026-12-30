// Correct the recognized text of a scan line by line (components/correct_text.html). Only the invisible text of the PDF
// changes, never the picture.
(() => {
  const dialog = document.getElementById('correct-text');
  if (!dialog) return;
  const part = name => dialog.querySelector(`[data-text-${name}]`);
  const words = dialog.dataset;
  const url = `/api/files/${words.file}`;
  const [lines, marks, error, save] = ['lines', 'marks', 'error', 'save'].map(part);
  const picture = dialog.querySelector('.text-sheet img');
  let overview;
  let page = 1;
  let shown = null; // the lines of the page as the server gave them
  let turn = 0; // counts the pages opened, so that a late answer is not shown on another page
  let saved = false;
  const changes = new Map(); // page -> Map(line -> { old, text })
  const forgotten = new Set();

  async function call(address, body) {
    const headers = { 'Content-Type': 'application/json' };
    const token = document.querySelector('meta[name="csrf-token"]');
    if (token && token.content) headers['X-CSRF-Token'] = token.content;
    const options = body ? { method: 'POST', body: JSON.stringify(body) } : {};
    const response = await fetch(address, { cache: 'no-store', headers, ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : words.failed);
    return data;
  }

  const message = problem => (problem instanceof TypeError ? words.failed : problem.message);
  const fill = (text, values) => text.replace(/\{(\w+)\}/g, (whole, name) => values[name] ?? whole);

  function make(tag, text, name) {
    const element = document.createElement(tag);
    if (text) element.textContent = text;
    if (name) element.className = name;
    if (tag === 'button') element.type = 'button';
    return element;
  }

  const input = line => lines.children[line].querySelector('input');

  function mark(line) {
    [...marks.children].forEach((one, place) => one.classList.toggle('here', place === line));
  }

  function note(line) {
    const text = input(line).value;
    const old = shown.lines[line].text;
    const here = changes.get(page) || new Map();
    if (text.trim().split(/\s+/).join(' ') === old) here.delete(line);
    else here.set(line, { old, text });
    if (here.size) changes.set(page, here);
    else changes.delete(page);
    lines.children[line].classList.toggle('changed', here.has(line));
    ready();
  }

  function ready() {
    save.disabled = !changes.size && !forgotten.size;
  }

  function draw() {
    const here = changes.get(page) || new Map();
    lines.replaceChildren();
    marks.replaceChildren();
    shown.lines.forEach((line, place) => {
      const label = fill(words.line, { n: place + 1 });
      const item = make('li');
      const field = make('input');
      field.value = here.get(place)?.text ?? line.text;
      field.maxLength = 1000;
      field.autocomplete = 'off';
      field.spellcheck = false;
      field.setAttribute('aria-label', label);
      field.addEventListener('focus', () => mark(place));
      field.addEventListener('input', () => note(place));
      item.classList.toggle('changed', here.has(place));
      item.append(field);
      lines.append(item);
      const spot = make('button');
      const [left, top, right, bottom] = line.box.map(edge => edge * 100);
      Object.assign(spot.style, { left: `${left}%`, top: `${top}%`, width: `${right - left}%`, height: `${bottom - top}%` });
      spot.setAttribute('aria-label', `${label}: ${line.text}`);
      spot.tabIndex = -1; // with the keyboard, the fields next to the picture do the same
      spot.addEventListener('click', () => input(place).focus());
      marks.append(spot);
    });
  }

  /** Words the server is not sure of. It reads the page once more for this, so they come later. */
  async function findDoubts(mine) {
    part('reading').hidden = false;
    try {
      const { words: found } = await call(`${url}/text/pages/${page}/doubts`);
      if (mine !== turn) return;
      for (const one of found) {
        const item = lines.children[one.line];
        const word = shown.lines[one.line].words[one.word];
        const said = one.read ? fill(words.read, { word: word.text, read: one.read }) : fill(words.unsure, { word: word.text });
        item.classList.add('unsure');
        marks.children[one.line].classList.add('unsure');
        item.append(make('small', said));
        const jump = make('button', word.text);
        jump.setAttribute('aria-label', said);
        jump.addEventListener('click', () => input(one.line).focus());
        part('doubts').append(jump);
      }
      part('doubts').hidden = !found.length;
    } catch {
      // The text can be corrected without the marks.
    } finally {
      if (mine === turn) part('reading').hidden = true;
    }
  }

  async function show(number) {
    const mine = ++turn;
    page = number;
    shown = null;
    error.textContent = '';
    lines.replaceChildren();
    marks.replaceChildren();
    part('doubts').querySelectorAll('button').forEach(button => button.remove());
    part('doubts').hidden = part('reading').hidden = part('none').hidden = part('suggest').hidden = true;
    part('pages').hidden = overview.pages < 2;
    const name = fill(words.page, { n: page, total: overview.pages });
    part('pages').querySelector('span').textContent = name;
    for (const button of part('pages').querySelectorAll('button')) {
      const next = page + Number(button.dataset.step);
      button.disabled = next < 1 || next > overview.pages;
    }
    picture.alt = name;
    picture.src = `${url}/pages/${page}/thumbnail?width=1100`;
    try {
      const data = await call(`${url}/text/pages/${page}`);
      if (mine !== turn) return;
      shown = data;
      if (!data.can_correct || !data.lines.length) {
        part('none').textContent = data.can_correct ? words.empty : words.ownText;
        part('none').hidden = false;
        return;
      }
      draw();
      part('suggest').hidden = !overview.ai;
      findDoubts(mine);
    } catch (problem) {
      if (mine === turn) error.textContent = message(problem);
    }
  }

  function showLost() {
    const list = part('lost').querySelector('[data-lost-lines]');
    list.replaceChildren();
    for (const one of overview.lost) {
      const item = make('li', fill(words.lost, { page: one.page ?? '–', old: one.old, new: one.new }));
      const drop = make('button', words.forget, 'turn-text');
      drop.addEventListener('click', () => {
        forgotten.add(one.id);
        item.remove();
        part('lost').hidden = !list.children.length;
        ready();
        save.focus();
      });
      item.append(' ', drop);
      list.append(item);
    }
    part('lost').hidden = !overview.lost.length;
  }

  async function open() {
    changes.clear();
    forgotten.clear();
    turn++;
    part('edit').hidden = save.hidden = false;
    part('saved').hidden = part('lost').hidden = part('pages').hidden = part('suggest').hidden = true;
    lines.replaceChildren();
    marks.replaceChildren();
    picture.removeAttribute('src');
    error.textContent = part('said').textContent = '';
    ready();
    dialog.showModal();
    try {
      overview = await call(`${url}/text`);
      showLost();
      await show(1);
    } catch (problem) {
      error.textContent = message(problem);
    }
  }

  document.addEventListener('click', event => {
    if (event.target.closest('[data-correct-text]')) open();
  });
  part('close').addEventListener('click', () => dialog.close());
  part('pages').addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button) show(page + Number(button.dataset.step));
  });
  part('suggest').addEventListener('click', async () => {
    const mine = turn;
    const button = part('suggest');
    button.disabled = true;
    error.textContent = '';
    try {
      const { lines: found } = await call(`${url}/text/pages/${page}/suggestions`, {});
      if (mine !== turn) return;
      lines.querySelectorAll('[data-suggestion]').forEach(one => one.remove());
      for (const one of found) {
        const accept = make('button', `${fill(words.suggested, { text: one.text })} ${words.accept}`, 'turn-text');
        accept.dataset.suggestion = '';
        accept.addEventListener('click', () => {
          input(one.line).value = one.text;
          note(one.line);
          accept.remove();
          input(one.line).focus();
        });
        lines.children[one.line].append(accept);
      }
      if (found.length) lines.querySelector('[data-suggestion]').focus();
      else part('said').textContent = error.textContent = words.noSuggestions;
    } catch (problem) {
      if (mine === turn) error.textContent = message(problem);
    } finally {
      button.disabled = false;
    }
  });
  save.addEventListener('click', async () => {
    save.disabled = true;
    error.textContent = '';
    dialog.inert = true;
    let done = false;
    try {
      const forget = [...forgotten];
      const pages = changes.size ? [...changes.keys()] : [page];
      for (const number of pages) {
        const changed = [...(changes.get(number) || [])].map(([line, { old, text }]) => ({ line, old, text }));
        await call(`${url}/text`, { page: number, state: overview.state, lines: changed, forget });
        saved = true;
        changes.delete(number); // what is saved is not sent again when a later page fails
      }
      done = true;
      part('edit').hidden = save.hidden = true;
      part('saved').hidden = false;
      part('details').hidden = !overview.ai;
    } catch (problem) {
      error.textContent = message(problem);
      ready();
    } finally {
      dialog.inert = false;
      if (done) part('saved').focus();
    }
  });
  part('details').addEventListener('click', async () => {
    part('details').disabled = true;
    try {
      await call(`${url}/reprocess`, {});
      dialog.close();
    } catch (problem) {
      error.textContent = message(problem);
      part('details').disabled = false;
    }
  });
  dialog.addEventListener('close', () => {
    turn++;
    if (saved) window.location.reload();
  });
})();
