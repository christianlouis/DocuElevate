// Document facts (#1524): the "what is coming up" page and the "In this letter" block share these helpers.
// Every value from the server is shown with x-text, never as HTML.

function factFormatDate(value, locale) {
  if (!value) return '';
  const parts = value.split('-').map(Number);
  return new Date(parts[0], parts[1] - 1, parts[2]).toLocaleDateString(locale || undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
  });
}

function factFormatAmount(cents, currency, locale) {
  if (cents === null || cents === undefined) return '';
  try {
    return new Intl.NumberFormat(locale || undefined, { style: 'currency', currency: currency || 'EUR' }).format(cents / 100);
  } catch {
    return (cents / 100).toFixed(2) + ' ' + (currency || '');
  }
}

function factsBase(locale) {
  return {
    locale,
    editing: null,
    form: { due_date: '', amount: '', label: '' },
    busy: false,
    error: false,

    date(value) { return factFormatDate(value, this.locale); },
    amount(fact) { return factFormatAmount(fact.amount_cents, fact.currency, this.locale); },

    startEdit(fact) {
      this.editing = fact.id;
      this.form = {
        due_date: fact.due_date || '',
        amount: fact.amount_cents === null ? '' : (fact.amount_cents / 100).toFixed(2),
        label: fact.label || '',
      };
    },

    cancelEdit() { this.editing = null; },

    async send(url, method, body) {
      this.busy = true;
      this.error = false;
      try {
        const response = await fetch(url, {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: body === undefined ? undefined : JSON.stringify(body),
        });
        if (!response.ok) throw new Error();
        return true;
      } catch {
        this.error = true;
        return false;
      } finally {
        this.busy = false;
      }
    },

    async setStatus(fact, status) {
      if (await this.send('/api/facts/' + fact.id, 'PATCH', { status })) await this.reload();
    },

    async saveEdit(fact) {
      const body = { label: this.form.label.trim(), due_date: this.form.due_date || null };
      const text = String(this.form.amount).trim().replace(',', '.');
      if (text) {
        const value = Math.round(parseFloat(text) * 100);
        if (!Number.isFinite(value) || value < 0) { this.error = true; return; }
        body.amount_cents = value;
        body.currency = fact.currency || 'EUR';
      } else if (fact.amount_cents !== null) {
        body.amount_cents = null;
      }
      if (!body.label) { this.error = true; return; }
      if (await this.send('/api/facts/' + fact.id, 'PATCH', body)) {
        this.editing = null;
        await this.reload();
      }
    },

    async remove(fact) {
      if (await this.send('/api/facts/' + fact.id, 'DELETE')) await this.reload();
    },
  };
}

function upcomingPage(locale) {
  return Object.assign(factsBase(locale), {
    status: 'open',
    groups: [],
    total: 0,
    loaded: false,
    loadFailed: false,

    async init() { await this.reload(); },

    async reload() {
      this.loadFailed = false;
      try {
        const response = await fetch('/api/facts?limit=200&status=' + encodeURIComponent(this.status));
        if (!response.ok) throw new Error();
        const data = await response.json();
        this.groups = data.groups;
        this.total = data.total;
      } catch {
        this.loadFailed = true;
      }
      this.loaded = true;
    },

    async show(status) {
      this.status = status;
      this.editing = null;
      await this.reload();
    },
  });
}

function documentFacts(fileId, canEdit, locale) {
  return Object.assign(factsBase(locale), {
    fileId,
    canEdit,
    items: [],
    loaded: false,
    adding: false,
    kinds: ['payment_due', 'deadline', 'appointment', 'contract_end', 'cancel_by', 'price_change'],
    add: { kind: 'deadline', due_date: '', amount: '', label: '' },

    async init() { await this.reload(); },

    async reload() {
      try {
        const response = await fetch('/api/files/' + this.fileId + '/facts');
        if (response.ok) this.items = (await response.json()).facts;
      } catch {
        this.error = true;
      }
      this.loaded = true;
    },

    async create() {
      const body = { kind: this.add.kind, label: this.add.label.trim(), due_date: this.add.due_date || null };
      const text = String(this.add.amount).trim().replace(',', '.');
      if (text) {
        const value = Math.round(parseFloat(text) * 100);
        if (!Number.isFinite(value) || value < 0) { this.error = true; return; }
        body.amount_cents = value;
        body.currency = 'EUR';
      }
      if (!body.label || (!body.due_date && body.kind !== 'payment_due')) { this.error = true; return; }
      if (await this.send('/api/files/' + this.fileId + '/facts', 'POST', body)) {
        this.adding = false;
        this.add = { kind: 'deadline', due_date: '', amount: '', label: '' };
        await this.reload();
      }
    },
  });
}
