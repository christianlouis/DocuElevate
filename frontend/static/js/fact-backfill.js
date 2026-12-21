// Look for dates in older documents (#1528). Shows the estimate first; nothing starts without a click.
// Every value from the server is shown with x-text, never as HTML.

function factBackfill() {
  return {
    since: '',
    estimate: null,
    job: null,
    busy: false,
    error: false,
    timer: null,

    async init() {
      const day = new Date();
      day.setFullYear(day.getFullYear() - 1);
      this.since = day.toISOString().slice(0, 10);
      await this.refresh();
    },

    async refresh() {
      this.error = false;
      try {
        const response = await fetch('/api/facts/backfill?since=' + encodeURIComponent(this.since));
        if (!response.ok) throw new Error();
        const data = await response.json();
        this.estimate = data.estimate;
        this.job = data.job;
      } catch {
        this.error = true;
      }
      this.poll();
    },

    poll() {
      clearTimeout(this.timer);
      if (this.job && this.job.status === 'running') this.timer = setTimeout(() => this.refresh(), 5000);
    },

    async post(path, body) {
      this.busy = true;
      this.error = false;
      try {
        const response = await fetch(path, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: body === undefined ? undefined : JSON.stringify(body),
        });
        if (!response.ok) throw new Error();
        this.job = (await response.json()).job;
      } catch {
        this.error = true;
      } finally {
        this.busy = false;
      }
      this.poll();
    },

    start() { return this.post('/api/facts/backfill', { since: this.since }); },
    stop() { return this.post('/api/facts/backfill/stop'); },

    fill(text, values) {
      return Object.keys(values).reduce((out, key) => out.replace('{' + key + '}', values[key]), String(text));
    },
  };
}
