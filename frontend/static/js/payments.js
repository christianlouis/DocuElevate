// Payments and their receipts (#1606, #1618). All values are written with x-text; nothing goes into innerHTML.
function payments(year, locale, labels) {
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  return {
    labels, data: null, month: '', busy: false, error: '', note: '', open: null, choices: [], exportState: null, shareUrl: '',

    async init() { await this.load(); },

    async call(method, url, body) {
      const response = await fetch(url, {
        method, credentials: 'same-origin', cache: 'no-store',
        headers: { 'X-CSRF-Token': csrf(), 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail === 'nothing_to_export' ? labels.nothing : labels.error);
      return data;
    },

    async run(step) {
      this.busy = true; this.error = ''; this.note = '';
      try { await step(); } catch (e) { this.error = e instanceof TypeError ? labels.error : e.message; } finally { this.busy = false; }
    },

    async refresh() {
      this.data = await this.call('GET', '/api/payments/' + year + (this.month ? '?month=' + this.month : ''));
      this.open = null;
    },
    async load() { await this.run(() => this.refresh()); },

    async act(payment, what) {
      await this.run(async () => {
        await this.call('POST', '/api/payments/lines/' + payment.line_id + '/' + what);
        await this.refresh();
      });
    },
    async noReceipt(payment, value) {
      await this.run(async () => {
        await this.call('PUT', '/api/payments/lines/' + payment.line_id, { no_receipt_needed: value });
        await this.refresh();
      });
    },
    async choose(payment) {
      if (this.open === payment.line_id) { this.open = null; return; }
      await this.run(async () => {
        this.choices = (await this.call('GET', '/api/payments/lines/' + payment.line_id + '/candidates')).documents;
        this.open = payment.line_id;
      });
    },
    async link(payment, doc) {
      await this.run(async () => {
        await this.call('POST', '/api/payments/lines/' + payment.line_id + '/links', { file_ids: [doc.file_id] });
        await this.refresh();
      });
    },
    async matchAgain() {
      await this.run(async () => {
        await this.call('POST', '/api/payments/match');
        this.note = labels.matching;
      });
      if (this.error) return;
      await new Promise((resolve) => setTimeout(resolve, 5000));
      const note = this.note;
      await this.load();
      this.note = note;
    },

    async makePackage() {
      this.shareUrl = '';
      await this.run(async () => { this.exportState = await this.call('POST', '/api/payments/' + year + '/package'); });
      for (let i = 0; i < 120 && this.exportState?.status === 'pending' && !this.error; i++) {
        await new Promise((resolve) => setTimeout(resolve, 2000));
        try { this.exportState = await this.call('GET', '/api/tax-folder/exports/' + this.exportState.id); } catch { /* try again */ }
      }
    },
    async share() {
      await this.run(async () => {
        this.shareUrl = (await this.call('POST', '/api/tax-folder/exports/' + this.exportState.id + '/share', { hours: 24 })).url;
      });
    },

    money(cents, currency) {
      if (cents === null || cents === undefined) return '';
      return new Intl.NumberFormat(locale || undefined, { style: 'currency', currency: currency || 'EUR' }).format(cents / 100);
    },
    date(value) { return value ? new Date(value + 'T00:00:00').toLocaleDateString(locale || undefined) : ''; },
    docText(d) { return [this.date(d.date), d.sender, d.title].filter(Boolean).join(' · '); },
  };
}
