// The page that sends one document to somebody (/files/<id>/send). Uses letterCall() of letters.js.
function sendDocument(file) {
  return {
    texts: {}, form: { to: '', days: '7', password: '' }, max: 10,
    place: '', days: '7', password: '', links: [], mails: [], found: null,
    busy: '', error: '', status: '', canShare: typeof navigator.share === 'function',

    async init() {
      this.texts = JSON.parse(this.$root.dataset.texts);
      const start = JSON.parse(this.$root.dataset.start);
      this.max = start.max;
      Object.assign(this.form, { request_id: start.request_id, sender: start.sender, subject: start.subject, message: start.message, way: start.way });
      await this.load().catch(() => { this.error = this.texts.failed; });
    },

    async load() {
      const now = await letterCall('GET', `/api/files/${file}/sending`);
      this.mails = now.mails;
      this.links = [
        ...now.links.map((one) => ({ ...one, key: `link-${one.id}`, name: 'DocuElevate', path: `/api/shared-links/${one.id}` })),
        ...now.storage_links.map((one) => ({ ...one, key: `storage-${one.id}`, name: one.storage, path: `/api/storage-links/${one.id}` })),
      ];
    },

    async run(what, action) {
      if (this.busy) return;
      // Taken now: ending a link removes the button this was called from.
      const { error, status } = this.$refs;
      this.busy = what;
      this.error = this.status = '';
      try {
        await action();
      } catch (problem) {
        // Without an answer nobody knows whether it happened.
        this.error = problem.text || (problem.message === 'refused' ? this.texts.failed : this.texts.lost);
      } finally {
        this.busy = '';
        this.$nextTick(() => (this.error ? error : status).focus({ preventScroll: true }));
      }
    },

    addresses() {
      return [...new Set(this.form.to.split(/[\s,;]+/).filter(Boolean))];
    },

    add(address) {
      const all = this.addresses();
      if (!all.includes(address)) all.push(address);
      this.form.to = all.join(', ');
    },

    async mail() {
      await this.run('mail', async () => {
        const recipients = this.addresses();
        if (!recipients.length || recipients.length > this.max || !recipients.every((one) => /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(one))) {
          this.error = this.texts.recipients;
          return;
        }
        const { request_id, sender, subject, message, way, days, password } = this.form;
        const storage = /^\d+$/.test(way);
        const body = { request_id, sender, recipients, subject, message, way: storage ? 'storage' : way, days: days ? Number(days) : null };
        if (storage) body.integration_id = Number(way);
        if (way === 'link' && password) body.password = password;
        let answer;
        try {
          answer = await letterCall('POST', `/api/files/${file}/send-mail`, body);
        } catch (problem) {
          // The server said that nothing went out, so the next try is a new mail. A lost answer keeps the number.
          if (problem.message === 'refused') this.form.request_id = this.fresh();
          throw problem;
        }
        this.form.request_id = this.fresh();
        if (answer.status === 'failed') throw Object.assign(new Error('refused'), { text: answer.error });
        const list = answer.recipients.join(', ');
        this.status = (answer.status === 'sent' ? this.texts.sent : this.texts.unclear).replace('{names}', list);
        if (answer.refused.length) this.error = this.texts.refused.replace('{names}', answer.refused.join(', '));
        this.form.to = this.form.password = '';
        await this.load().catch(() => {});
      });
    },

    fresh() {
      return [...crypto.getRandomValues(new Uint8Array(16))].map((one) => one.toString(16).padStart(2, '0')).join('');
    },

    async link() {
      await this.run('link', async () => {
        this.found = null;
        const days = this.days ? Number(this.days) : null;
        let answer;
        if (this.place) {
          answer = await letterCall('POST', `/api/files/${file}/storage-links`, { integration_id: Number(this.place), days });
          if (answer.existing) {
            this.found = answer;
            return;
          }
        } else {
          const body = { file_id: file, expires_in_hours: days ? days * 24 : null };
          if (this.password) body.password = this.password;
          answer = await letterCall('POST', '/api/shared-links/', body);
          this.password = '';
        }
        this.status = this.texts.made;
        await this.load();
      });
    },

    async end(one) {
      await this.run('end', async () => {
        await letterCall('DELETE', one.path);
        this.status = one.reachable === false ? this.texts.gone : this.texts.ended;
        await this.load();
      });
    },

    async copy(url) {
      try {
        await navigator.clipboard.writeText(url);
        this.status = this.texts.copied;
      } catch {
        window.prompt('', url);
      }
    },

    share(url) {
      navigator.share({ title: this.form.subject, url }).catch(() => {});
    },

    // Only web addresses become links; the storage named this one.
    web(url) {
      return /^https?:\/\//i.test(url) ? url : '#';
    },

    day(iso) {
      return new Date(iso).toLocaleString(document.documentElement.lang || undefined, { dateStyle: 'medium', timeStyle: 'short' });
    },

    about(one) {
      const parts = [one.expires_at ? this.texts.until.replace('{date}', this.day(one.expires_at)) : this.texts.forever];
      if (one.has_password) parts.push(this.texts.password);
      if (one.views) parts.push(this.texts.views.replace('{count}', one.views));
      return parts.join(' · ');
    },
  };
}
