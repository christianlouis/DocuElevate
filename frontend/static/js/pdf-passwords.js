// Only retain the caller's display fields. Credentials never enter Alpine state.
function pdfPasswordEntry({ id, label, created_at, last_used_at, use_count }) {
  if (!Number.isSafeInteger(id) || id < 1 || typeof label !== 'string') throw new Error();
  return { id, label, created_at, last_used_at, use_count };
}

async function loadPdfPasswords() {
  const response = await fetch('/api/pdf-passwords', { cache: 'no-store' });
  if (!response.ok) throw new Error();
  return (await response.json()).map(pdfPasswordEntry);
}

function pdfPasswords() {
  const dates = new Intl.DateTimeFormat(document.documentElement.lang || undefined, { dateStyle: 'medium' });
  return {
    entries: [], loading: true, loadFailed: false, busy: false,
    editing: null, deleting: null, draft: '', error: '', status: '',

    async init() {
      this.loading = true;
      this.loadFailed = false;
      try {
        this.entries = await loadPdfPasswords();
      } catch {
        this.loadFailed = true;
      } finally {
        this.loading = false;
      }
    },

    date(value) {
      return value ? dates.format(new Date(value)) : this.$refs.messages.dataset.never;
    },

    add() {
      if (this.busy || this.entries.length >= 25) return;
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
