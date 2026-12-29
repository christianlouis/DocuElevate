// The page of the address book (/account/addresses): search, correct, add and remove entries.
function addressBook() {
  const empty = { name: '', extra: '', street: '', zip: '', city: '', country: '' };
  const url = '/api/letters/addresses';
  return {
    entries: [], total: 0, query: '', loaded: false, busy: false, status: '', error: '', editing: null, form: { ...empty },
    asked: 0,

    init() {
      this.load();
    },

    async call(method, path, body) {
      const options = { method, cache: 'no-store' };
      if (body) {
        options.headers = { 'Content-Type': 'application/json' };
        options.body = JSON.stringify(body);
      }
      const response = await fetch(path, options);
      if (!response.ok) throw new Error('refused');
      return response.status === 204 ? null : response.json();
    },

    async load(more = false) {
      this.asked += 1;
      const mine = this.asked;
      const offset = more ? this.entries.length : 0;
      try {
        const page = await this.call('GET', `${url}?q=${encodeURIComponent(this.query.trim())}&offset=${offset}`);
        if (mine !== this.asked) return;
        this.entries = more ? [...this.entries, ...page.entries] : page.entries;
        this.total = page.total;
        this.loaded = true;
      } catch {
        if (mine === this.asked) this.error = this.$refs.messages.dataset.error;
      }
    },

    open(entry) {
      this.editing = entry ? entry.id : 0;
      this.form = { ...empty, ...(entry ? entry.address : {}) };
      this.status = this.error = '';
      this.$nextTick(() => document.getElementById('address-name')?.focus());
    },

    async change(action, text) {
      if (this.busy) return;
      this.busy = true;
      this.status = this.error = '';
      try {
        await action();
        this.editing = null;
        this.status = this.$refs.messages.dataset[text];
        await this.load();
      } catch {
        this.error = this.$refs.messages.dataset.error;
      } finally {
        this.busy = false;
      }
    },

    save() {
      const id = this.editing;
      return this.change(() => this.call(id ? 'PUT' : 'POST', id ? `${url}/${id}` : url, this.form), 'saved');
    },

    remove(entry) {
      return this.change(() => this.call('DELETE', `${url}/${entry.id}`), 'removed');
    },

    line(entry) {
      const { extra, street, zip, city, country } = entry.address;
      return [extra, street, `${zip} ${city}`.trim(), country].filter(Boolean).join(', ');
    },

    day(entry) {
      if (!entry.letter_day) return '';
      return new Intl.DateTimeFormat(document.documentElement.lang || undefined, { dateStyle: 'medium' })
        .format(new Date(`${entry.letter_day}T12:00:00`));
    },
  };
}

// The switch below the address book: whether Google Maps checks addresses for this account.
function addressCheckChoice(enabled) {
  return {
    on: enabled, saving: false, failed: false,

    async save() {
      this.saving = true;
      this.failed = false;
      try {
        const response = await fetch('/api/letters/addresses/check', {
          method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: this.on }),
        });
        if (!response.ok) throw new Error('refused');
      } catch {
        this.on = !this.on;
        this.failed = true;
      } finally {
        this.saving = false;
      }
    },
  };
}
