// Year binder to print (#1619). All values are written with x-text.
function yearBinder(initialYear) {
  return {
    year: initialYear, scope: 'all', order: 'oldest', excluded: [], data: null,
    loading: true, error: false, busy: false, job: null, timer: null,

    async init() { await this.load(); },

    query() {
      const query = new URLSearchParams({ year: this.year, scope: this.scope, order: this.order });
      this.excluded.forEach((key) => query.append('exclude', key));
      return query;
    },

    async load() {
      this.loading = true;
      this.error = false;
      try {
        const response = await fetch('/api/binders/preview?' + this.query(), { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.data = await response.json();
      } catch {
        this.error = true;
      } finally {
        this.loading = false;
      }
    },

    toggle(key) {
      this.excluded = this.excluded.includes(key) ? this.excluded.filter((k) => k !== key) : [...this.excluded, key];
      this.load();
    },

    years() {
      const now = new Date().getFullYear();
      return Array.from({ length: 12 }, (_, i) => now - i);
    },

    async start() {
      this.busy = true;
      this.error = false;
      try {
        const response = await fetch('/api/binders', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ year: this.year, scope: this.scope, order: this.order, exclude: this.excluded }),
        });
        if (!response.ok) throw new Error();
        this.job = await response.json();
        this.poll();
      } catch {
        this.error = true;
      } finally {
        this.busy = false;
      }
    },

    poll() {
      clearTimeout(this.timer);
      if (!this.job || this.job.status !== 'pending') return;
      this.timer = setTimeout(async () => {
        try {
          const response = await fetch('/api/binders/' + this.job.id, { cache: 'no-store' });
          if (response.ok) this.job = await response.json();
        } catch { /* try again */ }
        this.poll();
      }, 3000);
    },
  };
}
