// Calendar subscription page (#1526). The URL is shown once, right after it was created.
function calendarFeed() {
  return {
    enabled: null, url: '', busy: false, error: '', status: '', copied: false,

    async init() {
      try {
        const response = await fetch('/api/calendar-feed', { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.enabled = (await response.json()).enabled === true;
      } catch {
        this.error = this.$refs.messages.dataset.error;
      }
    },

    async create() {
      await this.send('POST', this.$refs.messages.dataset.created);
    },

    async switchOff() {
      await this.send('DELETE', this.$refs.messages.dataset.off);
    },

    async send(method, done) {
      if (this.busy) return;
      this.busy = true;
      this.error = this.status = '';
      this.copied = false;
      try {
        const response = await fetch('/api/calendar-feed', { method });
        const data = await response.json();
        if (!response.ok) throw new Error();
        this.enabled = data.enabled === true;
        this.url = typeof data.url === 'string' ? data.url : '';
        this.status = done;
      } catch {
        this.error = this.$refs.messages.dataset.error;
      } finally {
        this.busy = false;
      }
    },

    async copy() {
      try {
        await navigator.clipboard.writeText(this.url);
        this.copied = true;
      } catch {
        this.$refs.link.select();
      }
    },
  };
}
