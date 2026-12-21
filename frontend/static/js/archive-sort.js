/* Sort an imported archive as copies (#1610). All text comes from the server or is set with x-text. */
function archiveSort(labels) {
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  return {
    labels, sources: [], enabled: false, integrationId: null, slice: true,
    preview: null, run: null, loading: true, busy: false, error: '', timer: null,

    async init() {
      try {
        const response = await fetch('/api/archive-sort/sources', { credentials: 'same-origin' });
        if (!response.ok) throw new Error();
        const data = await response.json();
        this.sources = data.sources || [];
        this.enabled = !!data.enabled;
        this.integrationId = this.sources.length ? this.sources[0].integration_id : null;
      } catch {
        this.error = this.labels.state_failed;
      } finally {
        this.loading = false;
      }
    },

    query() {
      const params = new URLSearchParams({ integration_id: String(this.integrationId) });
      if (this.slice) params.set('days', '90');
      return params.toString();
    },

    csvUrl() { return '/api/archive-sort/plan.csv?' + this.query(); },

    async loadPreview() {
      this.busy = true; this.error = ''; this.run = null;
      try {
        const response = await fetch('/api/archive-sort/preview?' + this.query(), { credentials: 'same-origin' });
        if (!response.ok) throw new Error();
        this.preview = await response.json();
      } catch {
        this.error = this.labels.state_failed;
      } finally {
        this.busy = false;
      }
    },

    async startRun() {
      this.busy = true; this.error = '';
      try {
        const response = await fetch('/api/archive-sort/runs', {
          method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() },
          body: JSON.stringify({
            integration_id: this.integrationId, days: this.slice ? 90 : null, expected_total: this.preview.total,
          }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) { this.error = typeof data.detail === 'string' ? data.detail : this.labels.state_failed; return; }
        this.run = data;
        this.poll();
      } finally {
        this.busy = false;
      }
    },

    poll() {
      clearTimeout(this.timer);
      if (!this.run || this.run.state === 'done' || this.run.state === 'failed') return;
      this.timer = setTimeout(async () => {
        const response = await fetch('/api/archive-sort/runs/' + this.run.id, { credentials: 'same-origin' });
        if (response.ok) this.run = await response.json();
        this.poll();
      }, 3000);
    },
  };
}
