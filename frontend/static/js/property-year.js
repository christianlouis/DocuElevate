// Property year file (#1621). All values are written with x-text.
function propertyYear(code, initialYear) {
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  return {
    code, year: initialYear, data: null, loading: true, error: false, busy: false,

    async init() { await this.load(); },

    async load() {
      this.loading = true;
      this.error = false;
      try {
        const response = await fetch('/api/properties/' + this.code + '/years/' + this.year, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.data = await response.json();
      } catch {
        this.error = true;
      } finally {
        this.loading = false;
      }
    },

    years() {
      const now = new Date().getFullYear();
      return Array.from({ length: 12 }, (_, i) => now - i);
    },

    months(item) { return (item.missing_months || []).map((m) => String(m).padStart(2, '0')).join(', '); },

    async toggle(item) {
      const keys = this.data.expected.filter((e) => (e.key === item.key ? !e.not_applicable : e.not_applicable)).map((e) => e.key);
      this.busy = true;
      try {
        const response = await fetch('/api/properties/' + this.code + '/years/' + this.year + '/not-applicable', {
          method: 'PUT', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() }, body: JSON.stringify({ keys }),
        });
        if (!response.ok) throw new Error();
        await this.load();
      } catch {
        this.error = true;
      } finally {
        this.busy = false;
      }
    },
  };
}
