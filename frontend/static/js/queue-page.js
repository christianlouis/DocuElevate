// /admin/queue: keeps the document list fresh, starts documents again and loads the technical numbers on demand.
(function () {
  const REFRESH_MS = 10000;

  // "document_processor\x06\x163" is a priority lane of document_processor. One line per queue, empty ones left out.
  function sumLanes(queues) {
    const totals = new Map();
    for (const [name, length] of Object.entries(queues || {})) {
      const base = name.split('\x06')[0];
      totals.set(base, (totals.get(base) || 0) + (length || 0));
    }
    return [...totals].filter(([, length]) => length > 0).sort((a, b) => b[1] - a[1]);
  }

  // The server's message is only shown as text. Without one the page's own sentence is used.
  async function post(url, fallback, body) {
    const options = { method: 'POST' };
    if (body) Object.assign(options, { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const response = await fetch(url, options);
    if (response.ok) return;
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === 'string' ? data.detail : fallback);
  }

  function start(list) {
    const stale = document.getElementById('progressStale');
    let busy = 0;
    let loading = false;

    async function refresh() {
      if (busy || loading || document.hidden) return;
      loading = true;
      try {
        const query = new URLSearchParams(window.location.search);
        query.set('part', 'list');
        const response = await fetch('/admin/queue?' + query, { headers: { Accept: 'text/html' } });
        // A redirect means the session ended: never paste the sign-in page into the list.
        if (!response.ok || response.redirected) throw new Error('refresh');
        const html = await response.text();
        if (busy) return;
        const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
        // Rendered and escaped by our own template admin/queue_list.html.
        list.innerHTML = html;
        window.showLocalTimes(list);
        if (focused) list.querySelector(`[data-key="${focused}"]`)?.focus();
        stale.classList.add('hidden');
      } catch {
        stale.classList.remove('hidden');
      } finally {
        loading = false;
      }
    }

    list.addEventListener('click', async (event) => {
      const button = event.target.closest('button[data-restart], button[data-deliver]');
      if (!button || button.disabled) return;
      const message = button.closest('li').querySelector('[data-message]');
      button.disabled = true;
      busy += 1;
      let failed = false;
      try {
        if (button.dataset.restart) {
          await post(`/api/files/${button.dataset.restart}/reprocess`, list.dataset.error);
        } else {
          for (const step of button.dataset.steps.split(',')) {
            const url = `/api/files/${button.dataset.deliver}/retry-subtask?subtask_name=${encodeURIComponent(step)}`;
            await post(url, list.dataset.error);
          }
        }
        message.textContent = button.dataset.restart ? list.dataset.restarted : list.dataset.delivering;
      } catch (error) {
        failed = true;
        message.textContent = error instanceof TypeError ? list.dataset.error : error.message;
        button.disabled = false;
      }
      message.classList.toggle('text-red-700', failed);
      message.classList.toggle('text-green-700', !failed);
      message.classList.remove('hidden');
      // Leave the answer on the screen long enough to read it.
      setTimeout(() => { busy -= 1; }, 5000);
    });

    window.showLocalTimes(list);
    setInterval(refresh, REFRESH_MS);
    document.addEventListener('visibilitychange', refresh);
  }

  function startTechnical(details) {
    const state = document.getElementById('technicalState');
    const numbers = document.getElementById('technicalNumbers');
    const queues = document.getElementById('technicalQueues');
    details.addEventListener('toggle', async () => {
      if (!details.open) return;
      state.textContent = state.dataset.loading;
      try {
        const response = await fetch('/api/queue/stats');
        if (!response.ok) throw new Error('stats');
        const data = await response.json();
        const unreachable = data.queue_state === 'unreachable' || data.total_queued === null;
        const partial = data.queue_state === 'partial';
        state.textContent = unreachable ? state.dataset.unreachable : partial ? state.dataset.partial : '';
        const show = (name, value) => { numbers.querySelector(`[data-number="${name}"]`).textContent = value; };
        show('workers', data.celery?.workers_online ?? 0);
        show('active', data.celery?.active?.length ?? 0);
        show('queued', unreachable ? '?' : partial ? `≥ ${data.total_queued}` : data.total_queued);
        numbers.hidden = false;
        queues.replaceChildren(...sumLanes(data.queues).map(([name, length]) => {
          const row = document.createElement('li');
          row.textContent = `${name}: ${length}`;
          return row;
        }));
      } catch {
        state.textContent = state.dataset.error;
      }
    });
  }

  if (typeof module !== 'undefined') module.exports = { sumLanes };
  if (typeof document === 'undefined') return;
  document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('progressList');
    if (list) start(list);
    const details = document.getElementById('queueTechnical');
    if (details) startTechnical(details);
  });
})();
