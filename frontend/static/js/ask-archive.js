// Ask questions about the whole archive (#478), in the classic and the new interface.
// The page brings the markup in <template> elements; answers and titles only ever go in as text.
(function () {
  'use strict';

  const root = document.getElementById('ask-archive');
  if (!root) return;
  const texts = JSON.parse(document.getElementById('ask-archive-texts').textContent);
  const find = (name, from = root) => from.querySelector(`[data-${name}]`);
  const log = find('log');
  const form = find('form');
  const field = form.elements.question;
  const again = find('new');
  const examples = find('examples');
  const placeholder = field.placeholder;
  const LONGEST = 6 * 60 * 1000; // the research itself ends after five minutes
  let history = [];
  let running = null;

  async function call(path, body, method = body ? 'POST' : 'GET') {
    const headers = { Accept: 'application/json' };
    if (body) headers['Content-Type'] = 'application/json';
    if (method !== 'GET') headers['X-CSRF-Token'] = document.querySelector('meta[name="csrf-token"]')?.content || '';
    const response = await fetch(path, {
      method, headers, credentials: 'same-origin', body: body && JSON.stringify(body), signal: running?.signal,
    });
    if (!response.ok) throw Object.assign(new Error('Request failed'), { status: response.status });
    return response.json();
  }

  function show(element, text) {
    element.textContent = text;
    element.hidden = !text;
  }

  /** Wait for a question that reads many documents, and say how far it is. */
  async function research(job, turn) {
    const path = `/api/knowledge/research/${encodeURIComponent(job.job_id)}`;
    running.path = path;
    const end = Date.now() + LONGEST;
    while (job.state === 'queued' || job.state === 'running') {
      if (Date.now() > end) throw new Error('Took too long');
      if (job.total_documents) {
        const text = texts.reading.replace('{done}', job.processed_documents).replace('{total}', job.total_documents);
        find('answer', turn).textContent = text;
      }
      await new Promise((resolve) => { setTimeout(resolve, 1500); });
      running.signal.throwIfAborted();
      job = await call(path);
    }
    if (job.state !== 'completed' || !job.result) throw new Error('No result');
    return job.result;
  }

  /** Put the answer in as text, and turn its [1] into links to the documents. */
  function write(element, answer, sources) {
    const byNumber = new Map(sources.map((source) => [String(source.number), source]));
    element.replaceChildren();
    for (const part of answer.split(/(\[\d+(?:\s*[,;]\s*\d+)*\])/)) {
      const numbers = /^\[[\d\s,;]+\]$/.test(part) ? part.match(/\d+/g) : null;
      if (!numbers || !numbers.every((number) => byNumber.has(number))) {
        element.append(part);
        continue;
      }
      for (const number of numbers) {
        const link = document.createElement('a');
        link.href = `/files/${Number(byNumber.get(number).document_id)}`;
        link.target = '_blank';
        link.rel = 'noopener';
        link.className = 'text-blue-600 hover:underline dark:text-blue-400'; // classic interface
        link.textContent = `[${number}]`;
        link.title = byNumber.get(number).title || '';
        element.append(link);
      }
    }
  }

  function day(value) {
    const date = new Date(`${value}T00:00:00`);
    return value && !Number.isNaN(date.getTime()) ? date.toLocaleDateString(document.documentElement.lang || undefined) : '';
  }

  function list(turn, sources) {
    const target = find('list', turn);
    for (const source of sources) {
      const line = find('source').content.cloneNode(true);
      line.querySelector('a').href = `/files/${Number(source.document_id)}`;
      find('number', line).textContent = source.number;
      find('title', line).textContent = source.title || source.filename
        || texts.document.replace('{number}', source.document_id);
      find('details', line).textContent = [source.sender, day(source.date)].filter(Boolean).join(' · ');
      target.append(line);
    }
    find('sources', turn).hidden = !sources.length;
  }

  function finish(turn, result) {
    const answer = find('answer', turn);
    const sources = Array.isArray(result.sources) ? result.sources : [];
    if (!result.retrieved_count) {
      answer.textContent = texts.nothing;
    } else {
      write(answer, result.answer, sources);
      list(turn, sources);
    }
    const coverage = result.coverage || {};
    if (coverage.index_complete === false) show(find('note', turn), texts.indexIncomplete);
    else if (coverage.truncated) show(find('note', turn), texts.partial);
  }

  function busy(active) {
    find('send').disabled = active;
    root.querySelectorAll('[data-example]').forEach((button) => { button.disabled = active; });
  }

  async function ask(question) {
    const turn = find('turn').content.firstElementChild.cloneNode(true);
    const mine = running = new AbortController();
    find('question', turn).textContent = question;
    const answer = find('answer', turn);
    answer.textContent = texts.searching;
    const stop = find('stop', turn);
    stop.hidden = false;
    stop.addEventListener('click', () => cancel(mine));
    log.append(turn);
    examples.hidden = true;
    again.hidden = false;
    field.value = '';
    field.placeholder = texts.followUp;
    busy(true);
    turn.scrollIntoView({ block: 'nearest' });
    try {
      let result = await call('/api/knowledge/chat', { message: question, history: history.slice(-12), limit: 12 });
      if (result.job_id) result = result.result || await research(result, turn);
      finish(turn, result);
      // The API takes at most 4000 characters per message.
      history.push(
        { role: 'user', content: question },
        { role: 'assistant', content: (result.answer || texts.nothing).slice(0, 4000) },
      );
    } catch (error) {
      if (mine.signal.aborted) answer.textContent = texts.stopped;
      else answer.textContent = { 403: texts.aiOff, 429: texts.busy }[error.status] || texts.failed;
      if (running === mine && !field.value) field.value = question;
    } finally {
      stop.hidden = true;
      if (running === mine) {
        running = null;
        busy(false);
      }
    }
  }

  function cancel(controller) {
    if (!controller || controller.signal.aborted) return;
    controller.abort();
    if (controller.path) {
      fetch(`${controller.path}/cancel`, {
        method: 'POST',
        credentials: 'same-origin',
        keepalive: true,
        headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '' },
      }).catch(() => {}); // the research also ends by itself
    }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const question = field.value.trim();
    if (question && !running) ask(question);
  });
  field.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    form.requestSubmit();
  });
  examples.addEventListener('click', (event) => {
    const button = event.target.closest('[data-example]');
    if (button && !running) ask(button.textContent.trim());
  });
  again.addEventListener('click', () => {
    const before = running;
    running = null;
    cancel(before);
    history = [];
    log.replaceChildren();
    field.value = '';
    field.placeholder = placeholder;
    examples.hidden = false;
    again.hidden = true;
    busy(false);
    field.focus();
  });
  window.addEventListener('pagehide', (event) => { if (!event.persisted) cancel(running); });
  field.focus();
})();
