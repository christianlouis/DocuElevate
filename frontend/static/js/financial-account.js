// One account with its transactions (#1632). All values are written with x-text; nothing goes into innerHTML.
function financialAccount(id, labels) {
  const locale = document.documentElement.lang || undefined;
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  const emptyMapping = () => ({
    date: '', amount: '', debit: '', credit: '', value_date: '', counterparty: '', reference: '', currency: '', invert: false,
  });
  return {
    labels, account: null, book: { months: [], month: '', lines: [] }, unread: [], timer: null, busy: false, error: '', notes: [],
    columns: [], sample: [], mapping: emptyMapping(), preview: null,

    async init() { await this.load(''); },

    async call(method, path, body) {
      const response = await fetch('/api/financial-accounts/' + id + path, {
        method, credentials: 'same-origin', cache: 'no-store', headers: { 'X-CSRF-Token': csrf() }, body,
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (response.status === 404) throw new Error(labels.not_found);
        throw new Error(labels.errors[data.detail] || labels.errors.other);
      }
      return data;
    },

    async run(step) {
      this.busy = true; this.error = ''; this.notes = [];
      try { await step(); } catch (e) { this.error = e.message; } finally { this.busy = false; }
    },

    async load(month) {
      await this.run(async () => {
        const data = await this.call('GET', '/lines' + (month ? '?month=' + month : ''));
        this.account = data.account;
        this.book = { months: data.months, month: data.month || '', lines: data.lines };
        this.unread = data.unread;
        this.watch();
      });
    },

    // While the AI reads a statement, look again now and then, without touching what the person is doing.
    watch() {
      clearTimeout(this.timer);
      if (!this.unread.some((s) => s.state === 'waiting')) return;
      this.timer = setTimeout(async () => {
        try {
          const waiting = this.unread.filter((s) => s.state === 'waiting').map((s) => s.file_id);
          const data = await this.call('GET', '/lines' + (this.book.month ? '?month=' + this.book.month : ''));
          const left = new Set(data.unread.map((s) => s.file_id));
          this.unread = data.unread;
          if (waiting.some((file) => !left.has(file))) {
            await this.load(this.book.month);
            this.notes = [labels.ai_done];
            return;
          }
        } catch { /* the next look may work */ }
        this.watch();
      }, 5000);
    },

    async readWithAi(statement) {
      await this.run(async () => {
        await this.call('POST', '/statements/' + statement.file_id + '/read-with-ai');
        statement.state = 'waiting';
        this.watch();
      });
    },

    async readStatements() {
      await this.run(async () => {
        const { queued } = await this.call('POST', '/read-statements');
        this.notes = [queued ? labels.read_queued.replace('__N__', String(queued)) : labels.read_nothing];
      });
    },

    reset() { this.columns = []; this.sample = []; this.mapping = emptyMapping(); this.preview = null; this.error = ''; this.notes = []; },

    async send(apply) {
      const file = this.$refs.file.files[0];
      if (!file) return;
      let imported = null;
      await this.run(async () => {
        const form = new FormData();
        form.append('file', file);
        form.append('apply', String(apply));
        if (this.columns.length) form.append('mapping', JSON.stringify(this.mapping));
        const result = await this.call('POST', '/import', form);
        if (result.status === 'needs_mapping') {
          this.columns = result.columns; this.sample = result.sample; this.preview = null;
        } else if (result.status === 'imported') {
          imported = result;
        } else {
          this.preview = result;
          this.notes = [labels.preview.replace('__N__', String(result.lines)).replace('__FIRST__', this.day(result.first))
            .replace('__LAST__', this.day(result.last)).replace('__NEW__', String(result.new))];
          if (result.pending) this.notes.push(labels.preview_pending.replace('__N__', String(result.pending)));
          if (result.unreadable) this.notes.push(labels.preview_unreadable.replace('__N__', String(result.unreadable)));
        }
      });
      if (imported) {
        await this.load(imported.last.slice(0, 7));
        this.reset();
        this.$refs.file.value = '';
        this.$refs.file.dispatchEvent(new Event('change', { bubbles: true }));
        this.notes = [labels.imported.replace('__N__', String(imported.new))];
      }
    },

    async forgetMapping() {
      await this.run(async () => { await this.call('DELETE', '/csv-mapping'); this.account.csv_mapping = false; });
    },

    name() {
      const a = this.account;
      return a ? [a.institution, a.label].filter(Boolean).join(' · ') + (a.number_masked ? ' · ' + a.number_masked : '') : '';
    },
    sum(sign) {
      const totals = {};
      for (const line of this.book.lines) {
        if (line.amount_cents * sign > 0) totals[line.currency] = (totals[line.currency] || 0) + line.amount_cents;
      }
      const parts = Object.entries(totals).map(([currency, cents]) => this.money(cents, currency));
      return parts.length ? parts.join(' + ') : this.money(0, 'EUR');
    },
    day(iso) { return new Date(iso + 'T12:00:00').toLocaleDateString(locale); },
    money(cents, currency) { return new Intl.NumberFormat(locale, { style: 'currency', currency }).format(cents / 100); },
  };
}
