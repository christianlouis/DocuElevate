// Monthly receipts session (#1620). All values are written with x-text; nothing goes into innerHTML.
function receiptsMonth(month, locale, labels) {
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  const money = new Intl.NumberFormat(locale || undefined, { style: 'currency', currency: 'EUR' });
  return {
    month, labels, data: null, loading: true, error: false, busy: false,
    reminder: null, reminderForm: { enabled: false, weekday: 5, week: 1 },

    async init() { await Promise.all([this.load(), this.loadReminder()]); },

    async load() {
      this.loading = true;
      this.error = false;
      try {
        const response = await fetch('/api/receipt-months/' + this.month, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.data = await response.json();
      } catch {
        this.error = true;
      } finally {
        this.loading = false;
      }
    },

    async loadReminder() {
      try {
        const response = await fetch('/api/receipt-months/reminder', { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.reminder = await response.json();
        this.reminderForm = { enabled: this.reminder.enabled, weekday: this.reminder.weekday, week: this.reminder.week };
      } catch { this.error = true; }
    },

    shift(step) {
      let year = Number(this.month.slice(0, 4));
      let number = Number(this.month.slice(5, 7)) + step;
      if (number < 1) { number = 12; year -= 1; }
      if (number > 12) { number = 1; year += 1; }
      return year + '-' + String(number).padStart(2, '0');
    },

    weekdays() {
      const format = new Intl.DateTimeFormat(locale || undefined, { weekday: 'long' });
      return Array.from({ length: 7 }, (_, i) => format.format(new Date(Date.UTC(2024, 0, 1 + i))));
    },

    amount(doc) {
      const item = doc.items.find((i) => i.amount_cents !== null && i.amount_cents !== undefined);
      return item ? money.format(item.amount_cents / 100) : '';
    },

    async send(url, method, body) {
      this.busy = true;
      try {
        const response = await fetch(url, {
          method, credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() },
          body: body ? JSON.stringify(body) : undefined,
        });
        if (!response.ok) throw new Error();
        return await response.json().catch(() => ({}));
      } catch {
        this.error = true;
        return null;
      } finally {
        this.busy = false;
      }
    },

    accountName(a) {
      return [a.institution, a.label].filter(Boolean).join(' ') + (a.last4 ? ' …' + a.last4 : '');
    },

    async accountMonth(a, body) {
      const saved = await this.send('/api/receipt-months/' + this.month + '/accounts/' + a.account_id, 'PUT', body);
      if (saved) await this.load();
      return saved;
    },

    // The hash makes the file count for this account and month even if its number cannot be read.
    async uploadStatement(a, input) {
      const file = input.files[0];
      if (!file) return;
      this.error = false;
      this.busy = true;
      try {
        const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
        const hash = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
        const form = new FormData();
        form.append('file', file);
        const response = await fetch('/api/ui-upload', {
          method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF-Token': csrf() }, body: form,
        });
        if (!response.ok) throw new Error();
        await this.accountMonth(a, { upload_hash: hash });
      } catch {
        this.error = true;
      } finally {
        this.busy = false;
        input.value = '';
      }
    },

    async confirmGroup(purpose) {
      if (await this.send('/api/receipt-months/' + this.month + '/confirm', 'POST', { purpose })) await this.load();
    },

    async setStatus(item, status) {
      if (await this.send('/api/tax-items/' + item.id, 'PATCH', { status })) await this.load();
    },

    async post(action) {
      if (await this.send('/api/receipt-months/' + this.month + '/' + action, 'POST')) await this.load();
    },

    async saveReminder() {
      const saved = await this.send('/api/receipt-months/reminder', 'PUT', this.reminderForm);
      if (saved) this.reminder = saved;
    },
  };
}
