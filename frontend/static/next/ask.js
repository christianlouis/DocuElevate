// Question page of the new interface (#1753). An answer is sent once the time to take it back is over, because
// giving a letter to somebody also puts a copy into their storage, and no undo could fetch that back.
(function () {
  'use strict';

  const { questions, total, text } = JSON.parse(document.getElementById('ask-data').textContent);
  const body = document.getElementById('ask-body');
  const desk = document.getElementById('ask-desk');
  let answered = 0;
  let waiting = null; // the last answer, not sent yet
  const sending = new Set();

  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);

  function make(tag, className, content) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (content !== undefined) element.textContent = content;
    if (tag === 'button') element.type = 'button';
    return element;
  }

  // ── Answering ──────────────────────────────────────────────────────────
  /** Send an answer. When that fails, its question comes back. */
  async function send(answer, keepalive = false) {
    if (waiting === answer) waiting = null;
    const running = window.ui.api(answer.path, { method: 'POST', body: answer.body, keepalive });
    sending.add(running);
    try {
      await running;
    } catch (error) {
      if (error.status === 404 || error.status === 409) {
        window.ui.notice(text.gone);
        return;
      }
      answered -= 1;
      questions.unshift(answer.question);
      draw();
      window.ui.notice(document.body.dataset.error);
    } finally {
      sending.delete(running);
    }
  }

  // Every answer carries its own question: a failed one may have put another in front meanwhile.
  function settle(question, message, path, data) {
    questions.splice(questions.indexOf(question), 1);
    const answer = { question, path, body: data };
    answered += 1;
    // The strip of the answer before goes away here, which sends that one.
    window.ui.notice(message, {
      undo: async () => {
        waiting = null;
        answered -= 1;
        questions.unshift(answer.question);
        draw();
      },
      gone: () => { if (waiting === answer) send(answer); },
    });
    waiting = answer;
    draw();
  }

  function give(question, people, everyone = false) {
    const path = `/api/tribes/${encodeURIComponent(question.tribe_id)}/inbox/${encodeURIComponent(question.file_id)}/assign`;
    const names = people.map((person) => person.name).join(', ');
    settle(question, everyone ? text.givenAll : fill(text.given, { name: names }), path, {
      user_ids: people.map((person) => person.id), everyone,
    });
  }

  function keep(question) {
    settle(question, text.kept, `/api/attention/missing-page/${encodeURIComponent(question.file_id)}/keep`);
  }

  // Leaving the page is an answer to "do you want to take it back?". A link waits until the answer has arrived, so
  // that the next page already knows it.
  document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.target || (!waiting && !sending.size)) return;
    event.preventDefault();
    const unsent = questions.length;
    if (waiting) await send(waiting);
    await Promise.allSettled([...sending]);
    if (questions.length === unsent) location.assign(link.href);
  });
  window.addEventListener('pagehide', () => { if (waiting) send(waiting, true); });

  // ── Drawing ────────────────────────────────────────────────────────────
  function word(content, label, color, action) {
    const button = make('button', color ? 'word' : 'word mark');
    if (color) button.dataset.color = color;
    if (label) button.setAttribute('aria-label', label);
    button.append(make('span', '', content));
    button.addEventListener('click', action);
    return button;
  }

  function sheet(file, page, pages, className, label) {
    const button = make('button', className);
    button.setAttribute('aria-label', label);
    const paper = make('span', 'paper');
    button.append(paper);
    window.ui.picture(paper, `/api/files/${encodeURIComponent(file)}/pages/${page}/thumbnail?width=${pages ? 400 : 900}`);
    button.addEventListener('click', () => window.ui.view(file, page, pages || 1));
    return button;
  }

  async function mark(question, paper) {
    if (!question.reasons.some((reason) => reason.value)) return;
    try {
      const place = await window.ui.api(`/api/attention/letters/${encodeURIComponent(question.file_id)}/mark`);
      const spot = make('span', 'spot');
      ['left', 'top', 'width', 'height'].forEach((side) => { spot.style[side] = `${Number(place[side])}%`; });
      paper.append(spot);
    } catch { /* nothing on the page to mark: the sentence next to it says why */ }
  }

  function drawWho(question) {
    const why = question.reasons.map((reason) => fill(text.why[reason.signal] || '', reason)).join(' ');
    body.append(make('p', '', question.likely.length ? why : text.nobody));
    const shown = question.likely.length ? question.likely : question.members;
    const words = make('div', 'words');
    if (shown.length > 5) words.classList.add('crowd');
    else if (shown.length > 3) words.classList.add('many');
    else if (shown.some((person) => person.name.length > 9)) words.classList.add('long');
    shown.forEach((person) => {
      words.append(word(person.name, fill(text.for, { name: person.name }), person.color, () => give(question, [person])));
    });
    const others = make('p', 'else', `${text.orFor} `);
    const button = make('button', 'inline', text.someoneElse);
    button.addEventListener('click', () => openOthers(question));
    others.append(button);
    body.append(words, others);

    const paper = sheet(question.file_id, 1, 0, 'bigpaper', text.zoom);
    desk.append(paper);
    mark(question, paper);
  }

  function drawPage(question) {
    const known = question.total ? text.pageWhy : text.pageWhyShort;
    body.append(make('p', '', fill(known, question)));
    const words = make('div', 'words small');
    words.append(word(text.rescan, '', '', () => window.ui.open('rescan')), word(text.keep, '', '', () => keep(question)));
    body.append(words);

    // The gap lies between the pages next to it; when nobody knows where it is, after the first ones.
    const { pages } = question;
    const place = question.missing_page ? Math.min(question.missing_page, pages + 1) : Math.min(pages, 2) + 1;
    const fan = make('div', 'fan');
    const add = (page) => fan.append(sheet(question.file_id, page, pages, '', fill(text.view, { n: page })));
    if (place > pages && place > 2) add(place - 2);
    if (place > 1) add(place - 1);
    const absent = make('div', 'absent');
    if (question.missing_page) absent.append(make('b', '', fill(text.page, { n: question.missing_page })));
    absent.append(make('span', '', text.absent));
    fan.append(absent);
    if (place <= pages) add(place);
    if (place === 1 && pages > 1) add(2);
    desk.append(fan);
  }

  function pageHeading(question) {
    if (question.missing_page) return fill(text.pageN, { n: question.missing_page });
    return question.missing > 1 ? fill(text.pageMany, { count: question.missing }) : text.pageOne;
  }

  function draw(focus = true) {
    const [question] = questions;
    body.replaceChildren();
    desk.replaceChildren();
    document.getElementById('ask').hidden = !question;
    document.getElementById('ask-done').hidden = Boolean(question);
    if (!question) {
      const more = total > answered; // the page brings a limited number of questions
      document.getElementById('ask-end').hidden = more;
      document.getElementById('ask-more').hidden = !more;
      if (focus) document.querySelector(`#${more ? 'ask-more' : 'ask-end'} [tabindex]`).focus();
      return;
    }
    const left = total - answered;
    document.getElementById('ask-left').textContent = left === 1 ? text.last : fill(text.left, { count: left });
    const heading = make('h1', '', question.kind === 'who' ? text.who : pageHeading(question));
    heading.tabIndex = -1;
    body.append(heading);
    desk.classList.toggle('gap', question.kind === 'page');
    (question.kind === 'who' ? drawWho : drawPage)(question);
    if (focus) heading.focus();
  }

  // ── Somebody else ──────────────────────────────────────────────────────
  const form = document.getElementById('others-form');

  let asked = null; // the question the dialog is about
  let chosen = []; // in the order of the clicks: the letter belongs to the first person

  function openOthers(question) {
    const list = document.getElementById('others-list');
    list.replaceChildren(...question.members.map((person) => {
      const label = make('label', 'choice');
      const avatar = make('span', 'avatar', person.name.slice(0, 1).toUpperCase());
      avatar.dataset.color = person.color;
      avatar.setAttribute('aria-hidden', 'true');
      const box = make('input');
      box.type = 'checkbox';
      box.value = person.id;
      label.append(avatar, make('span', '', person.name), box);
      return label;
    }));
    asked = question;
    chosen = [];
    window.ui.open('others');
  }

  form.addEventListener('change', (event) => {
    const person = asked.members.find((one) => one.id === event.target.value);
    if (event.target.checked) chosen.push(person);
    else chosen = chosen.filter((one) => one !== person);
  });
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!chosen.length) {
      form.querySelector('input')?.focus();
      return;
    }
    document.getElementById('others').close();
    give(asked, chosen);
  });
  document.getElementById('others-all').addEventListener('click', () => {
    document.getElementById('others').close();
    give(asked, [], true);
  });

  draw(false);
})();
