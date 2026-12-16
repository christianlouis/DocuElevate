// Only retain the caller's display fields. Credentials never enter Alpine state.
function pdfPasswordEntry({ id, label, created_at, last_used_at, use_count }) {
  if (!Number.isSafeInteger(id) || id < 1 || typeof label !== 'string') throw new Error();
  return { id, label, created_at, last_used_at, use_count };
}

const pdfPasswordPreferences = '/api/pdf-passwords/preferences';

function pdfPasswordState() {
  return {
    entries: [], loading: true, loadFailed: false, autoSave: null, preferenceFailed: false,

    async init() {
      // The list and the preference must remain usable independently.
      await Promise.all([this.loadEntries(), this.loadPreference()]);
    },

    async loadEntries() {
      this.loading = true;
      this.loadFailed = false;
      try {
        const response = await fetch('/api/pdf-passwords', { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.entries = (await response.json()).map(pdfPasswordEntry);
      } catch {
        this.loadFailed = true;
      } finally {
        this.loading = false;
      }
    },

    async loadPreference() {
      this.preferenceFailed = false;
      try {
        const response = await fetch(pdfPasswordPreferences, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (typeof data.auto_save !== 'boolean') throw new Error();
        this.autoSave = data.auto_save;
      } catch {
        // An unknown preference must not look like an explicit opt-out.
        this.autoSave = null;
        this.preferenceFailed = true;
      }
    },
  };
}

function pdfPasswords() {
  const dates = new Intl.DateTimeFormat(document.documentElement.lang || undefined, { dateStyle: 'medium' });
  return {
    ...pdfPasswordState(),
    busy: false, editing: null, deleting: null, draft: '', error: '', status: '',

    async setAutoSave(input) {
      if (this.busy || this.autoSave === null) return;
      const messages = this.$refs.messages.dataset;
      this.busy = true;
      this.error = this.status = '';
      try {
        const response = await fetch(pdfPasswordPreferences, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ auto_save: input.checked }),
        });
        const data = await response.json();
        if (!response.ok) {
          this.error = typeof data.detail === 'string' ? data.detail : messages.error;
          return;
        }
        if (typeof data.auto_save !== 'boolean') throw new Error();
        this.autoSave = data.auto_save;
        this.status = this.autoSave ? messages.enabled : messages.disabled;
      } catch {
        this.error = messages.error;
      } finally {
        input.checked = this.autoSave;
        this.busy = false;
      }
    },

    date(value) {
      return value ? dates.format(new Date(value)) : this.$refs.messages.dataset.never;
    },

    add() {
      if (this.busy) return;
      const input = this.$refs.password;
      const body = JSON.stringify({ label: this.$refs.label.value.trim(), password: input.value });
      input.value = '';
      return this.change('POST', '', body);
    },

    rename(id) {
      return this.change('PATCH', id, JSON.stringify({ label: this.draft.trim() }));
    },

    finish(id) {
      this.editing = this.deleting = null;
      this.draft = '';
      this.$nextTick(() => {
        const heading = document.getElementById('pdf-password-' + id);
        (heading || this.$refs.label).focus();
      });
    },

    async change(method, id, body) {
      if (this.busy) return;
      const messages = this.$refs.messages.dataset;
      this.busy = true;
      this.error = this.status = '';
      try {
        const response = await fetch('/api/pdf-passwords' + (id ? '/' + id : ''), {
          method, ...(body && { headers: { 'Content-Type': 'application/json' }, body }),
        });
        if (!response.ok) {
          const data = await response.json();
          this.error = typeof data.detail === 'string' ? data.detail : messages.error;
          return;
        }
        if (method === 'DELETE') {
          this.entries = this.entries.filter(entry => entry.id !== id);
          this.status = messages.deleted;
        } else {
          const saved = pdfPasswordEntry(await response.json());
          if (method === 'POST') {
            this.entries.unshift(saved);
            this.$refs.label.value = '';
            this.status = messages.created;
          } else {
            this.entries = this.entries.map(entry => entry.id === id ? saved : entry);
            this.status = messages.renamed;
          }
        }
        this.finish(method === 'DELETE' ? this.entries[0]?.id : id);
      } catch {
        this.error = messages.error;
      } finally {
        this.busy = false;
      }
    },
  };
}
