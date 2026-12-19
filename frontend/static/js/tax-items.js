// "Tax" line on the document page (#1529). Values are written with x-text only.
function documentTax(fileId, canEdit) {
  return {
    fileId, canEdit, items: [], categories: [], loaded: false, busy: false, error: false, adding: false,
    form: { category: 'other', tax_year: new Date().getFullYear() - 1 },

    async init() { await this.reload(); },

    async reload() {
      try {
        const response = await fetch('/api/files/' + this.fileId + '/tax-items');
        if (response.ok) {
          const data = await response.json();
          this.items = data.items;
          this.categories = data.categories;
        }
      } catch {
        this.error = true;
      }
      this.loaded = true;
    },

    async send(url, method, body) {
      this.busy = true;
      this.error = false;
      try {
        const response = await fetch(url, {
          method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined,
        });
        if (!response.ok) throw new Error();
        await this.reload();
        return true;
      } catch {
        this.error = true;
        return false;
      } finally {
        this.busy = false;
      }
    },

    setStatus(item, status) { return this.send('/api/tax-items/' + item.id, 'PATCH', { status }); },
    changeCategory(item, category) { return this.send('/api/tax-items/' + item.id, 'PATCH', { category }); },
    remove(item) { return this.send('/api/tax-items/' + item.id, 'DELETE'); },
    async create() {
      const year = parseInt(this.form.tax_year, 10);
      if (!Number.isInteger(year)) { this.error = true; return; }
      if (await this.send('/api/files/' + this.fileId + '/tax-items', 'POST',
        { category: this.form.category, tax_year: year })) this.adding = false;
    },
  };
}
