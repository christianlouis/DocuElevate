// Tax folder page (#1530). All values are written with x-text; money is formatted in the user's locale.
function taxFolder(initialYear, locale, labels) {
  const money = new Intl.NumberFormat(locale || undefined, { style: 'currency', currency: 'EUR' });
  return {
    year: initialYear, person: null, purpose: '', data: null, loading: true, error: false, busy: false,
    includeUnchecked: false, exportState: null, shareUrl: '', hours: 24, labels,
    datevMonth: '', datevPreview: null,

    async init() { await this.load(); },

    async load() {
      this.loading = true;
      this.error = false;
      try {
        const query = new URLSearchParams({ year: this.year });
        if (this.person) query.set('person', this.person);
        if (this.purpose) query.set('purpose', this.purpose);
        const response = await fetch('/api/tax-folder?' + query, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.data = await response.json();
        this.year = this.data.year;
        this.person = this.data.person;
      } catch {
        this.error = true;
      } finally {
        this.loading = false;
      }
    },

    money(cents) { return money.format((cents || 0) / 100); },
    label(category) { return this.labels[category] || category; },
    detailsText(item) {
      return [
        item.purpose ? this.labels['purpose_' + item.purpose] : '', item.project_label || '',
        item.travel_kind ? this.labels['travel_' + item.travel_kind] : '', item.source === 'agent' ? this.labels.from_agent : '',
      ].filter(Boolean).join(' · ');
    },
    personLabel(p) { return p.me ? this.labels.me : (p.household ? this.labels.household : p.name || p.key); },
    date(value) { return value ? new Date(value + 'T00:00:00').toLocaleDateString(locale || undefined) : ''; },
    hintText(hint) { return this.labels['hint_' + hint.kind] + (hint.names.length ? ' ' + hint.names.join(', ') : ''); },

    async post(url, body) {
      this.busy = true;
      this.error = false;
      try {
        const response = await fetch(url, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        if (!response.ok) throw new Error();
        return await response.json();
      } catch {
        this.error = true;
        return null;
      } finally {
        this.busy = false;
      }
    },

    async patch(item, status) {
      this.busy = true;
      try {
        const response = await fetch('/api/tax-items/' + item.id, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status }),
        });
        if (!response.ok) throw new Error();
        await this.load();
      } catch {
        this.error = true;
      } finally {
        this.busy = false;
      }
    },

    async confirmAll(category) {
      if (await this.post('/api/tax-folder/bulk-confirm', { year: this.year, person: this.person, category })) {
        await this.load();
      }
    },

    async startExport() {
      this.shareUrl = '';
      const state = await this.post('/api/tax-folder/exports', {
        year: this.year, person: this.person, include_unchecked: this.includeUnchecked,
      });
      if (!state) return;
      this.exportState = state;
      this.poll();
    },

    async loadDatevPreview() {
      const query = new URLSearchParams({ year: this.year, person: this.person });
      if (this.datevMonth) query.set('month', this.datevMonth);
      try {
        const response = await fetch('/api/tax-folder/datev-preview?' + query, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.datevPreview = await response.json();
      } catch { this.error = true; }
    },

    async startDatevExport() {
      this.shareUrl = '';
      const body = { year: this.year, person: this.person, format: 'datev' };
      if (this.datevMonth) body.month = Number(this.datevMonth);
      const state = await this.post('/api/tax-folder/exports', body);
      if (!state) return;
      this.exportState = state;
      this.poll();
    },

    async poll() {
      for (let i = 0; i < 120 && this.exportState && this.exportState.status === 'pending'; i++) {
        await new Promise((resolve) => setTimeout(resolve, 2000));
        try {
          const response = await fetch('/api/tax-folder/exports/' + this.exportState.id, { cache: 'no-store' });
          if (response.ok) this.exportState = await response.json();
        } catch { /* try again */ }
      }
    },

    async share() {
      const data = await this.post('/api/tax-folder/exports/' + this.exportState.id + '/share', { hours: this.hours });
      if (data) this.shareUrl = data.url;
    },

    async copy() {
      try { await navigator.clipboard.writeText(this.shareUrl); } catch { this.$refs.link.select(); }
    },
  };
}
