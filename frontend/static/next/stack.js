// Stack page of the new interface (#1752): cut, join, undo, and split the scan. Same API as the classic page.
(function () {
  'use strict';

  const source = JSON.parse(document.getElementById('stack-data').textContent);
  const { text } = source;
  let stack = source.stack;
  const root = document.getElementById('stack');
  const list = document.getElementById('letters');
  const title = document.getElementById('stack-title');
  const base = `/api/document-splits/${encodeURIComponent(stack.file_id)}`;
  const calm = matchMedia('(prefers-reduced-motion: reduce)');
  const sheets = new Map(); // page number -> its button, kept so that a picture is loaded once
  const DECIDED = 'stack-decided'; // the last decision, for the page of the next stack
  const opened = { parts: stack.parts, dropped: stack.dropped }; // the division this page was opened with, for "Cancel"
  const blank = new Set(); // pages that look empty, as far as their pictures are here
  const history = []; // earlier divisions, newest last
  let busy = false;
  // Whom the letters are for: the people to choose from (the owner of the scan first), what the pages say, and what
  // the person chose here, by the first page of a letter.
  let whom = { people: [], pages: [] };
  let asking = false;
  // Stacks come in blocks of ten. `open` counts those that wait, this one included, up to the end of the next block.
  const block = window.ui.block('stacks');
  let open = stack.open;
  let decidedHere = false;
  const chosen = new Map();

  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  const count = (n, one, many) => (n === 1 ? one : fill(many, { count: n }));
  const show = (id, visible) => { document.getElementById(id).hidden = !visible; };

  function make(tag, className, content) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (content !== undefined) element.textContent = content;
    return element;
  }

  // ── What the stack allows ──────────────────────────────────────────────
  const isSplit = () => stack.status === 'applying' || stack.status === 'applied';
  // Whoever comes from the page of a document wants to cut it now, whatever was decided about it before.
  const isJudged = () => !stack.cutting && !isSplit() && (stack.review === 'correct' || stack.review === 'wrong');
  const reading = () => stack.letters.length < stack.parts.length || stack.letters.some((letter) => !letter.title);
  const canEdit = () => !isSplit() && !isJudged() && !stack.recalculating;

  // A stack that stays one letter stays as it was scanned, so pages can only be thrown away when letters are made.
  const makesLetters = () => stack.review !== 'wrong' && (stack.parts.length > 1 || stack.cutting);
  const canDrop = () => canEdit() && makesLetters();
  const isDropped = (page) => makesLetters() && stack.dropped.includes(page);
  const pagesOf = ({ start, end }) => Array.from({ length: end - start + 1 }, (_, i) => start + i);
  /** The parts that still have a page when `dropped` are gone. */
  const kept = (parts, dropped) => parts.filter((part) => pagesOf(part).some((page) => !dropped.includes(page)));

  /** Pages that look empty and still lie in a letter. Never all pages there are. */
  function blanks() {
    if (!canDrop()) return [];
    const pages = stack.parts.flatMap(pagesOf).filter((page) => blank.has(page) && !isDropped(page));
    return kept(stack.parts, [...stack.dropped, ...pages]).length ? pages : [];
  }

  /** Letters and left-out pages in page order. */
  function segments() {
    const result = [];
    let next = 1;
    const gap = (end) => { if (end >= next) result.push({ gap: true, start: next, end }); };
    stack.parts.forEach((part, index) => {
      gap(part.start - 1);
      result.push({ index, start: part.start, end: part.end });
      next = part.end + 1;
    });
    gap(stack.page_count || 0);
    return result;
  }

  // ── Whom a letter is for ───────────────────────────────────────────────
  const mayChoose = () => canEdit() && whom.people.length > 1;

  /** Places in whom.people: chosen here, else named on the first page that names somebody, else the only person named
   *  anywhere in the scan (enclosures carry no address), else the owner. */
  function placesOf({ start, end }) {
    if (chosen.has(start)) return chosen.get(start);
    const named = whom.pages.slice(start - 1, end).find((page) => page.length);
    if (named) return named;
    const all = [...new Set(whom.pages.flat())];
    return all.length === 1 ? all : [0];
  }

  /** The ids the server gets. The owner is named too, so that nothing addresses their letter to somebody else later. */
  const idsOf = (part) => (whom.people.length ? placesOf(part).map((place) => whom.people[place].id) : []);

  // ── Drawing ────────────────────────────────────────────────────────────
  function sheet(page) {
    if (!sheets.has(page)) {
      const button = make('button', 'sheet');
      button.type = 'button';
      button.dataset.view = page;
      button.setAttribute('aria-label', fill(text.view, { n: page }));
      const paper = make('span', 'paper');
      button.append(paper);
      window.ui.picture(paper, `/api/files/${encodeURIComponent(stack.file_id)}/pages/${page}/thumbnail?width=240`);
      paper.querySelector('img').addEventListener('load', (event) => {
        if (!looksBlank(event.target)) return;
        blank.add(page);
        const leaf = button.closest('.leaf');
        if (leaf && !leaf.querySelector('.bin') && blanks().includes(page)) leaf.append(bin(page));
        drawBlanks();
      }, { once: true });
      sheets.set(page, button);
    }
    return sheets.get(page);
  }

  /** True when hardly anything on the picture is darker than the paper. Fold lines and dust are faint or tiny, print
   *  is not. It only decides what is offered: a person throws the page away. */
  function looksBlank(image) {
    try {
      const canvas = make('canvas');
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      const context = canvas.getContext('2d', { willReadFrequently: true });
      context.drawImage(image, 0, 0);
      // The edge often shows the shadow of the scanner.
      const [x, y] = [Math.round(canvas.width * 0.04), Math.round(canvas.height * 0.03)];
      const { data } = context.getImageData(x, y, canvas.width - 2 * x, canvas.height - 2 * y);
      const shades = new Uint32Array(256);
      for (let i = 0; i < data.length; i += 4) shades[Math.round((data[i] + 2 * data[i + 1] + data[i + 2]) / 4)] += 1;
      const total = data.length / 4;
      let paper = 255;
      for (let seen = shades[255]; paper > 0 && seen < total / 2; seen += shades[paper]) paper -= 1;
      const darker = (by) => shades.slice(0, Math.max(0, paper - by)).reduce((sum, n) => sum + n, 0) / total;
      return paper > 150 && darker(70) < 0.0001 && darker(25) < 0.004;
    } catch {
      return false;
    }
  }

  /** The button on a page: throw it away, or take it back. */
  function bin(page) {
    const gone = isDropped(page);
    const button = make('button', gone ? 'bin back' : 'bin');
    button.type = 'button';
    button.dataset[gone ? 'keep' : 'drop'] = page;
    button.title = fill(gone ? text.keepPage : text.dropPage, { n: page });
    button.setAttribute('aria-label', button.title);
    button.append(document.getElementById(gone ? 'icon-undo' : 'icon-trash').content.cloneNode(true));
    return button;
  }

  function drawBlanks() {
    const pages = blanks();
    show('stack-blank', pages.length > 0);
    document.getElementById('stack-blank').replaceChildren(
      document.getElementById('icon-trash').content.cloneNode(true),
      count(pages.length, text.blankOne, text.blankMany),
    );
  }

  function tool(kind, key, page, label) {
    const button = make('button', kind);
    button.type = 'button';
    button.dataset[key] = page;
    button.title = label;
    button.setAttribute('aria-label', label);
    button.append(document.getElementById(kind === 'snip' ? 'icon-cut' : 'icon-join').content.cloneNode(true));
    return button;
  }

  function tag(content, color) {
    const element = make('span', 'tag', content);
    if (color) element.dataset.color = color;
    return element;
  }

  function range({ start, end, gap }) {
    if (!gap) {
      const pages = pagesOf({ start, end }).filter((page) => !isDropped(page));
      const [first, last] = [pages[0], pages[pages.length - 1]];
      const inside = pagesOf({ start: first, end: last }).filter(isDropped);
      if (inside.length) return fill(text.without, { range: range({ start: first, end: last, gap: true }), pages: inside.join(', ') });
      [start, end] = [first, last];
    }
    return start === end ? fill(text.page, { n: start }) : fill(text.range, { first: start, last: end });
  }

  function caption(segment) {
    const letter = stack.letters.find((one) => one.part === segment.index);
    const box = make(letter ? 'a' : 'div', 'caption');
    if (letter) box.href = letter.inbox ? `/tribe/${encodeURIComponent(letter.inbox)}/inbox` : `/files/${Number(letter.file_id)}`;
    box.append(make('b', '', letter?.title || fill(text.letter, { n: segment.index + 1 })));
    box.append(make('small', '', isSplit() && !letter?.title ? text.reading : range(segment)));
    const tags = make('span', 'tags');
    let people = letter ? letter.people : [stack.person].filter(Boolean);
    if (!letter && whom.people.length > 1) people = placesOf(segment).map((place) => whom.people[place]);
    const names = people.map((person) => tag(person.name, person.color));
    if (!letter && asking) people = []; // the pages are being read: rather nobody for a moment than the wrong person
    else if (!letter && mayChoose()) {
      const pick = make('button', 'pick');
      pick.type = 'button';
      pick.dataset.whom = segment.start;
      pick.setAttribute('aria-label', fill(text.whoFor, {
        n: segment.index + 1, name: people.map((person) => person.name).join(', '),
      }));
      pick.append(...names, document.getElementById('icon-pen').content.cloneNode(true));
      tags.append(pick);
    } else tags.append(...names);
    if (letter ? letter.waiting : stack.nobody) tags.append(tag(text.nobody));
    if (letter?.missing_page) tags.append(tag(fill(text.missingPage, { n: letter.missing_page })));
    else if (letter?.missing) tags.append(tag(count(letter.missing, text.missingOne, text.missingMany)));
    if (tags.childElementCount) box.append(tags);
    return { box, color: people[0]?.color, nobody: letter ? letter.waiting : stack.nobody };
  }

  function drawLetter(segment, editable) {
    const item = make('li', editable ? 'letter' : 'letter locked');
    if (editable && segment.index) item.append(tool('glue', 'join', segment.index, text.join));
    const article = make('article');
    const folder = make('div', 'folder');
    const { box, color, nobody } = caption(segment);
    if (nobody) folder.classList.add('nobody');
    else folder.dataset.color = color || 'stone';
    const offered = blanks();
    for (let page = segment.start; page <= segment.end; page += 1) {
      if (editable && page > segment.start) folder.append(tool('snip', 'cut', page, fill(text.cut, { n: page })));
      const leaf = make('div', isDropped(page) ? 'leaf dropped' : 'leaf');
      leaf.append(sheet(page));
      if (editable && (isDropped(page) || offered.includes(page))) leaf.append(bin(page));
      folder.append(leaf);
    }
    article.append(folder, box);
    item.append(article);
    return item;
  }

  function drawGap(segment, editable) {
    const item = make('li', 'letter locked gone');
    const article = make('article');
    const folder = make('div', 'folder');
    for (let page = segment.start; page <= segment.end; page += 1) {
      const holder = make('div');
      holder.append(sheet(page));
      if (editable) {
        const keep = make('button', 'textbtn', text.keep);
        keep.type = 'button';
        keep.dataset.keep = page;
        keep.setAttribute('aria-label', fill(text.keepPage, { n: page }));
        holder.append(keep);
      }
      folder.append(holder);
    }
    const box = make('div', 'caption');
    box.append(make('b', '', text.dropped), make('small', '', range(segment)));
    article.append(folder, box);
    item.append(article);
    return item;
  }

  // ── Cutting while leafing ──────────────────────────────────────────────
  let leafed = 0; // the page in the large view
  let said = ''; // what the last tap there did

  /** Below the large page: which letter it lies in, and the one thing that can be done with it. */
  function drawViewer() {
    const segment = leafed && canEdit() ? segments().find((one) => one.start <= leafed && leafed <= one.end) : null;
    show('view-tools', Boolean(segment) && stack.page_count > 1);
    if (!segment) return;
    const place = segment.gap ? text.dropped : `${fill(text.letter, { n: segment.index + 1 })} · ${range(segment)}`;
    document.getElementById('view-letter').textContent = said ? `${said} ${place}` : place;
    let [icon, label] = ['cut', fill(text.cut, { n: leafed })];
    if (segment.gap) [icon, label] = ['', fill(text.keepPage, { n: leafed })];
    else if (leafed === segment.start) [icon, label] = ['join', text.join];
    const button = document.getElementById('view-cut');
    button.replaceChildren(...(icon ? [document.getElementById(`icon-${icon}`).content.cloneNode(true)] : []), label);
    // The first page has nothing before it. The place stays, so that the arrows do not jump.
    button.classList.toggle('nothing', !segment.gap && segment.start === leafed && !segment.index);
    button.setAttribute('aria-disabled', String(busy));
    const gone = isDropped(leafed);
    show('view-drop', !segment.gap && canDrop() && (gone || kept(stack.parts, [...stack.dropped, leafed]).length > 0));
    const other = document.getElementById('view-drop');
    other.replaceChildren(
      document.getElementById(gone ? 'icon-undo' : 'icon-trash').content.cloneNode(true),
      fill(gone ? text.keepPage : text.dropPage, { n: leafed }),
    );
    other.setAttribute('aria-disabled', String(busy));
  }

  async function viewerTool(event) {
    if (busy || !canEdit()) return;
    const page = leafed;
    const segment = segments().find((one) => one.start <= page && page <= one.end);
    let step = [cut, page, text.wasCut];
    if (event.currentTarget.id === 'view-drop') step = isDropped(page) ? [keep, page, text.wasKept] : [drop, [page], text.wasDropped];
    else if (segment.gap) step = [keep, page, text.wasKept];
    else if (page === segment.start) step = [join, segment.index, text.wasJoined];
    const [change, where, words] = step;
    const changing = change(where);
    drawViewer(); // the pages already moved; the button waits until that is stored
    const stored = await changing;
    // The strip with the message lies behind this view, so the words stand here too.
    if (leafed === page) said = stored ? `✓ ${words}.` : document.body.dataset.error;
    drawViewer();
  }

  /** Count a decision about this stack, or with `back` that it was taken back. */
  function counts(back = false) {
    if (stack.cutting || decidedHere !== back) return;
    decidedHere = !back;
    open += back ? 1 : -1;
    block.add(back ? -1 : 1);
  }

  function drawBlock() {
    const bar = document.getElementById('stack-progress');
    const now = block.show(bar, open);
    bar.hidden = stack.cutting || now.size < 2;
    const finished = decidedHere && !now.left && now.size > 1;
    show('stack-finished', finished);
    show('stack-enough', finished && stack.has_next);
    if (!stack.has_next) return;
    const link = document.getElementById('stack-next');
    link.dataset.word ??= link.textContent;
    link.textContent = !finished ? link.dataset.word
      : now.following === 1 ? text.nextBlockOne : fill(text.nextBlock, { count: now.following });
  }

  function drawHead() {
    const parts = stack.parts.length;
    const heading = fill(text.heading, {
      pages: count(stack.page_count || 0, text.pagesOne, text.pagesMany),
      letters: count(parts, text.lettersOne, text.lettersMany),
    });
    let words = [heading, ''];
    if (stack.status === 'applying') words = [text.applying, text.applyingText];
    else if (stack.status === 'applied') words = [heading, stack.keep_whole ? text.appliedWhole : text.appliedText];
    else if (stack.recalculating) words = [heading, text.recalculating];
    else if (stack.review === 'wrong') words = [text.staysOne, text.staysOneText];
    else if (stack.review === 'correct') words = [text.noted, text.notedText];
    else if (stack.apply_failed) words = [heading, text.applyFailed];
    else if (stack.again) words = [heading, text.againText];
    else if (stack.cutting) words = [parts > 1 ? heading : text.cutTitle, text.cutText];
    [title.textContent, document.getElementById('stack-text').textContent] = words;

    const editable = canEdit();
    const cutting = editable && stack.cutting;
    show('stack-legend', editable && stack.page_count > 1 && !cutting);
    drawBlanks();
    show('stack-undo', isJudged() || (editable && history.length > 0));
    show('stack-single', editable && parts > 1 && !cutting);
    show('stack-done', editable && (parts > 1 || !cutting));
    if (document.getElementById('stack-cancel')) show('stack-cancel', cutting);
    ['stack-done', 'stack-single'].forEach((id) => { document.getElementById(id).disabled = asking; });
    if (document.getElementById('stack-skip')) show('stack-skip', editable);
    show('stack-whole', stack.can_keep_whole && (isSplit() || (editable && parts > 1)));
    show('stack-again', stack.status === 'applied' && stack.can_apply && stack.page_count > 1 && !reading());
    // The old version in one piece can be deleted, but only once every letter has been read from it.
    const old = stack.filed_whole && !stack.keep_whole;
    show('stack-open', stack.status === 'applied' && (stack.keep_whole || (old && !reading())));
    document.querySelector('#stack-open span').textContent = old ? text.oldWhole : text.openWhole;
    document.getElementById('stack-keep').checked = stack.keep_whole;
    show('stack-next', !editable && !stack.recalculating);
    document.getElementById('stack-done').textContent = cutting ? fill(text.cutInto, { count: parts })
      : parts > 1 ? text.done : text.oneLetter;
    drawBlock();
    drawViewer();
  }

  function move(element, frames, options) {
    if (!calm.matches) element.animate(frames, { easing: 'cubic-bezier(.2,.8,.25,1)', fill: 'backwards', ...options });
  }

  const visible = (box) => box.bottom > 0 && box.top < innerHeight;

  /** Draw everything. With `slide`, the pages glide from where they were. */
  function draw({ slide = false } = {}) {
    const before = new Map();
    if (slide && !calm.matches) sheets.forEach((element, page) => before.set(page, element.getBoundingClientRect()));
    drawHead();
    const editable = canEdit();
    list.replaceChildren(...segments().map((one) => (one.gap ? drawGap(one, editable) : drawLetter(one, editable))));
    // Read every place first and then animate, so that a large stack needs one layout.
    const moved = [...before].map(([page, from]) => [sheets.get(page), from, sheets.get(page).getBoundingClientRect()]);
    moved.forEach(([element, from, to]) => {
      if ((from.left === to.left && from.top === to.top) || !(visible(from) || visible(to))) return;
      move(element, [
        { transform: `translate(${from.left - to.left}px, ${from.top - to.top}px)` }, { transform: 'none' },
      ], { duration: 300 });
    });
  }

  /** Once per stack: the pages lie on one pile and find their letters. */
  function unfold() {
    const key = `stack-seen-${stack.file_id}`;
    try {
      if (sessionStorage.getItem(key)) return;
      sessionStorage.setItem(key, '1');
    } catch { return; }
    if (calm.matches || stack.cutting || !canEdit()) return;
    const board = list.parentElement.getBoundingClientRect();
    const x = board.left + board.width / 2;
    const y = Math.min(innerHeight * 0.58, board.top + board.height / 2);
    const boxes = [...sheets.values()].map((element) => [element, element.getBoundingClientRect()])
      .filter(([, box]) => visible(box)).slice(0, 40);
    boxes.forEach(([element, box], i) => {
      const pile = `translate(${x - box.left - box.width / 2 + i}px, ${y - box.top - box.height / 2 - i * 2}px) `
        + `rotate(${((i % 3) - 1) * 3}deg) scale(1.25)`;
      move(element, [{ transform: pile }, { transform: 'none' }], { duration: 560, delay: 250 + i * 35 });
    });
    list.querySelectorAll('.caption, .snip, .glue').forEach((element) => {
      if (visible(element.getBoundingClientRect())) {
        move(element, [{ opacity: 0 }, { opacity: 1 }], { duration: 300, delay: 600 + boxes.length * 35 });
      }
    });
  }

  // ── Changing ───────────────────────────────────────────────────────────
  /** Send one change. Resolves to true when it is stored; otherwise the page says so. */
  async function send(method, path, body) {
    if (busy) return false;
    busy = true;
    root.setAttribute('aria-busy', 'true');
    try {
      stack = { ...stack, ...await window.ui.api(base + path, { method, body }) };
      return true;
    } catch {
      window.ui.notice(document.body.dataset.error);
      return false;
    } finally {
      busy = false;
      root.removeAttribute('aria-busy');
    }
  }

  async function saveParts(parts, dropped = stack.dropped, remember = true) {
    if (busy) return false;
    const before = { parts: stack.parts, dropped: stack.dropped };
    parts = kept(parts, dropped);
    Object.assign(stack, { parts, dropped }); // show it at once, take it back when it cannot be stored
    draw({ slide: true });
    const stored = await send('PUT', '/parts', { parts, dropped });
    if (!stored) Object.assign(stack, before);
    else if (remember) history.push(before);
    if (stored) drawHead();
    else draw({ slide: true });
    return stored;
  }

  const focus = (selector) => (list.querySelector(selector) || title).focus();
  const copy = () => stack.parts.map((part) => ({ ...part }));

  /** Say `words` once the change is stored. */
  async function told(saving, words) {
    const stored = await saving;
    if (stored) window.ui.notice(words);
    return stored;
  }

  async function cut(page) {
    const parts = copy();
    const index = parts.findIndex((part) => part.start < page && page <= part.end);
    if (index < 0) return false;
    parts.splice(index, 1, { start: parts[index].start, end: page - 1 }, { start: page, end: parts[index].end });
    const saving = saveParts(parts);
    focus(`[data-join="${index + 1}"]`);
    return told(saving, text.wasCut);
  }

  async function join(index) {
    const parts = copy();
    const page = parts[index].start;
    parts.splice(index - 1, 2, { start: parts[index - 1].start, end: parts[index].end });
    const saving = saveParts(parts);
    focus(`[data-cut="${page}"]`);
    return told(saving, text.wasJoined);
  }

  async function keep(page) {
    const lies = stack.parts.some((part) => part.start <= page && page <= part.end);
    const parts = lies ? copy() : [...copy(), { start: page, end: page }].sort((a, b) => a.start - b.start);
    const saving = saveParts(parts, stack.dropped.filter((one) => one !== page));
    focus(`[data-view="${page}"]`);
    return told(saving, text.wasKept);
  }

  async function drop(pages) {
    const saving = saveParts(copy(), [...new Set([...stack.dropped, ...pages])].sort((a, b) => a - b));
    focus(`[data-keep="${pages[0]}"]`);
    return told(saving, pages.length > 1 ? text.wereDropped : text.wasDropped);
  }

  async function undo() {
    if (isJudged()) {
      if (!await send('POST', '/review', { review: null })) return;
      if (decidedHere) counts(true);
      else open += 1; // decided on an earlier visit, and open again
      draw();
    } else {
      const last = history[history.length - 1];
      if (!last || !await saveParts(last.parts, last.dropped, false)) return;
      history.pop();
      drawHead();
    }
    window.ui.notice(document.body.dataset.undone);
    if (document.getElementById('stack-undo').hidden) title.focus();
  }

  /** Back to the document, with the division as it was. */
  async function cancel() {
    if (busy) return;
    const changed = JSON.stringify([stack.parts, stack.dropped]) !== JSON.stringify([opened.parts, opened.dropped]);
    if (changed && !await saveParts(opened.parts, opened.dropped, false)) return;
    location.assign(stack.again ? `/files/splits?scan=${encodeURIComponent(stack.file_id)}` : `/files/${encodeURIComponent(stack.file_id)}`);
  }

  /** Cut a split stack once more. Its letters stay as they are until the new division is confirmed. */
  async function again() {
    if (busy) return;
    busy = true;
    try {
      location.assign((await window.ui.api(`${base}/start?again=true`, { method: 'POST' })).path);
    } catch (error) {
      busy = false;
      window.ui.notice(error.status === 409 && typeof error.detail === 'string' ? error.detail : document.body.dataset.error);
    }
  }

  /** The box shows the new state at once; it falls back when the choice cannot be stored. */
  async function keepWhole() {
    const keeps = document.getElementById('stack-keep').checked;
    const before = stack.keep_whole;
    stack.keep_whole = keeps; // a redraw while it is being stored keeps the tick; taken back when it cannot be stored
    const stored = await send('POST', '/keep-whole', { keep: keeps });
    if (!stored) stack.keep_whole = before;
    drawHead();
    if (stored) window.ui.notice(keeps ? text.keptWhole : text.notKept);
  }

  /** Say in place of the buttons that a decision is on its way, or with `stored` that it has arrived. */
  function tell(words, stored = false) {
    const place = document.getElementById('stack-said');
    place.parentElement.classList.toggle('said', Boolean(words));
    const mark = make('span', stored ? 'mark stored' : 'mark', stored ? '✓' : '');
    mark.setAttribute('aria-hidden', 'true');
    place.replaceChildren(...(words ? [mark, make('span', '', words)] : []));
  }

  /** Store a decision, confirm it where the button was, and go on to the next stack.
   *  Resolves to true when the page stays, because no other stack waits or a block is finished. */
  async function decide(path, body, words, canUndo) {
    if (busy) return false;
    tell(text.saving);
    if (!await send('POST', path, body)) {
      tell('');
      return false;
    }
    tell(words, true);
    counts();
    drawBlock();
    busy = true; // nothing else changes this stack while the confirmation is read
    await new Promise((resolve) => { setTimeout(resolve, 900); });
    if (stack.has_next && (stack.cutting || block.state(open).left)) {
      try {
        sessionStorage.setItem(DECIDED, JSON.stringify({ scan: stack.file_id, words, canUndo }));
      } catch { /* the next stack opens without the note */ }
      location.assign(stack.next);
      return false;
    }
    busy = false;
    tell('');
    return true;
  }

  /** On the next stack: what happened to the one before, and the way back to it. */
  function recall() {
    let last;
    try {
      last = JSON.parse(sessionStorage.getItem(DECIDED));
      sessionStorage.removeItem(DECIDED);
    } catch { return; }
    if (!last || last.scan === stack.file_id) return;
    const undoLast = async () => {
      await window.ui.api(`/api/document-splits/${encodeURIComponent(last.scan)}/review`, { method: 'POST', body: { review: null } });
      block.add(-1);
      location.assign(`/files/splits?scan=${encodeURIComponent(last.scan)}`);
    };
    window.ui.notice(fill(text.before, { what: last.words }), last.canUndo ? { undo: undoLast } : {});
  }

  async function judge(review) {
    // Kept as one letter, it goes to somebody else only when all of its parts would.
    const ids = stack.parts.map(idsOf);
    const same = ids.every((one) => one.join() === ids[0].join());
    const body = review === 'wrong' && same ? { review, people: ids[0] } : { review };
    if (!await decide('/review', body, review === 'wrong' ? text.staysOne : text.noted, true)) return;
    draw();
    title.focus();
  }

  function done() {
    if (stack.parts.length < 2) judge('wrong');
    else if (!stack.can_apply) judge('correct');
    else {
      document.getElementById('confirm-text').textContent = fill(stack.again ? text.confirmAgain : stack.keep_whole ? text.confirmWhole : text.confirm, { n: stack.parts.length });
      const left = stack.dropped.length;
      show('confirm-dropped', left > 0);
      document.getElementById('confirm-dropped').textContent = left ? count(left, text.leftOne, text.leftMany) : '';
      const counts = whom.people.map((person) => [person, stack.parts.filter((part) => idsOf(part).includes(person.id)).length])
        .filter(([, letters]) => letters);
      document.getElementById('confirm-people').replaceChildren(...counts.map(([person, letters]) => (
        make('li', '', fill(letters === 1 ? text.forOne : text.forMany, { name: person.name, count: letters })))));
      const others = counts.some(([person]) => person !== whom.people[0]);
      show('confirm-people', others);
      show('confirm-hint', others);
      window.ui.open('confirm');
    }
  }

  async function apply() {
    document.getElementById('confirm').close();
    const parts = stack.parts.map((part) => ({ ...part, people: idsOf(part) }));
    if (!await decide('/apply', { parts, dropped: stack.dropped }, text.applying, false)) return;
    history.length = 0;
    stack.again = false;
    draw();
    title.focus();
    watch();
  }

  /** Ask whom the pages name. Without an answer the page works as before. */
  async function readPeople() {
    if (!canEdit() || stack.nobody || !stack.can_apply) return;
    asking = true;
    draw();
    try {
      whom = await window.ui.api(`${base}/people`);
    } catch { /* no suggestion */ }
    asking = false;
    draw();
  }

  /** Let the person tick everyone the letter is for. Only the button takes the choice over. */
  function choose(start) {
    const current = placesOf(stack.parts.find((part) => part.start === start));
    const boxes = whom.people.map((person, place) => {
      const box = make('input');
      box.type = 'checkbox';
      box.checked = current.includes(place);
      return box;
    });
    const ticked = () => boxes.flatMap((box, place) => (box.checked ? [place] : []));
    const save = document.getElementById('whom-save');
    save.disabled = !ticked().length;
    document.getElementById('whom-people').replaceChildren(...whom.people.map((person, place) => {
      const label = make('label', 'choice');
      const avatar = make('span', 'avatar', person.name.slice(0, 1).toUpperCase());
      avatar.dataset.color = person.color;
      avatar.setAttribute('aria-hidden', 'true');
      label.append(avatar, make('span', '', person.name), boxes[place]);
      boxes[place].addEventListener('change', () => { save.disabled = !ticked().length; });
      return label;
    }));
    save.onclick = () => {
      const places = ticked();
      chosen.set(start, places);
      document.getElementById('whom').close();
      draw();
      focus(`[data-whom="${start}"]`);
      window.ui.notice(fill(text.nowFor, { name: places.map((place) => whom.people[place].name).join(', ') }));
    };
    window.ui.open('whom');
  }

  /** Ask again, ever more slowly, until the worker is done and every letter has been read. */
  async function watch() {
    const waiting = () => stack.recalculating || stack.status === 'applying' || (stack.status === 'applied' && reading());
    for (let wait = 2000, spent = 0; waiting() && spent < 15 * 60 * 1000; spent += wait, wait = Math.min(wait * 1.3, 15000)) {
      await new Promise((resolve) => { setTimeout(resolve, wait); });
      const before = JSON.stringify(stack);
      try {
        if (stack.status !== 'applied') stack = { ...stack, ...await window.ui.api(base) };
        if (isSplit()) stack.letters = (await window.ui.api(`${base}/letters`)).letters;
      } catch (error) {
        if (error.status === 403 || error.status === 404) return;
      }
      if (JSON.stringify(stack) !== before) {
        const focused = list.contains(document.activeElement);
        draw();
        if (focused) title.focus();
      }
    }
  }

  list.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    if (button.dataset.view) window.ui.view(stack.file_id, Number(button.dataset.view), stack.page_count);
    else if (busy) return;
    else if (button.dataset.whom) choose(Number(button.dataset.whom));
    else if (button.dataset.cut) cut(Number(button.dataset.cut));
    else if (button.dataset.join) join(Number(button.dataset.join));
    else if (button.dataset.keep) keep(Number(button.dataset.keep));
    else if (button.dataset.drop) drop([Number(button.dataset.drop)]);
  });
  document.getElementById('viewer').addEventListener('view', (event) => {
    leafed = event.detail.page;
    said = '';
    drawViewer();
  });
  document.getElementById('view-cut').addEventListener('click', viewerTool);
  document.getElementById('view-drop').addEventListener('click', viewerTool);
  document.getElementById('stack-blank').addEventListener('click', () => { if (!busy) drop(blanks()); });
  document.getElementById('stack-undo').addEventListener('click', undo);
  document.getElementById('stack-cancel')?.addEventListener('click', cancel);
  document.getElementById('stack-again').addEventListener('click', again);
  document.getElementById('stack-single').addEventListener('click', () => judge('wrong'));
  document.getElementById('stack-keep').addEventListener('change', keepWhole);
  document.getElementById('stack-done').addEventListener('click', done);
  document.getElementById('confirm-yes').addEventListener('click', apply);

  // "Back" may bring this page out of the browser's memory as it was when it was left.
  window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });

  draw();
  recall();
  unfold();
  watch();
  readPeople();
})();
