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

// One request shares a single time limit on the server, so a long list goes out in small groups.
const LOCKED_GROUP = 5;

// Nested in pdfPasswords(), whose entries and loadEntries() it uses.
function pdfLocked() {
  return {
    locked: [], lockedLoading: true, lockedFailed: false, retrying: false, lockedStatus: '', lockedError: '',

    init() {
      return this.loadLocked();
    },

    get waiting() {
      return this.locked.filter(file => file.state !== 'unlocked');
    },

    async loadLocked() {
      this.lockedLoading = true;
      this.lockedFailed = false;
      try {
        const response = await fetch('/api/pdf-passwords/locked', { cache: 'no-store' });
        if (!response.ok) throw new Error();
        this.locked = (await response.json()).map(({ id, name, created_at }) => {
          if (!Number.isSafeInteger(id) || id < 1 || typeof name !== 'string') throw new Error();
          return { id, name, created_at, state: '', message: '' };
        });
      } catch {
        this.lockedFailed = true;
      } finally {
        this.lockedLoading = false;
      }
    },

    mark(ids, state, message = '') {
      for (const file of this.locked) {
        if (ids.includes(file.id)) Object.assign(file, { state, message });
      }
    },

    // Every PDF that is still locked is checked against all saved passwords. The browser never sees a password.
    async retryLocked() {
      if (this.retrying) return;
      const texts = this.$refs.locked.dataset;
      const ids = this.waiting.map(file => file.id);
      if (!ids.length) return;
      this.retrying = true;
      this.lockedError = '';
      this.mark(ids, '');
      let unlocked = 0;
      let wrong = 0;
      try {
        for (let start = 0; start < ids.length; start += LOCKED_GROUP) {
          this.lockedStatus = texts.progress.replace('{done}', start).replace('{total}', ids.length);
          const group = ids.slice(start, start + LOCKED_GROUP);
          this.mark(group, 'checking');
          const response = await fetch('/api/files/unlock-batch', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ try_saved: true, file_ids: group }),
          });
          const data = await response.json();
          // A rate-limited group can include PDFs that were unlocked before the limit.
          if (Array.isArray(data.unlocked)) {
            this.mark(group, '');
            this.mark(data.unlocked, 'unlocked', texts.unlocked);
            this.mark(data.wrong_password, 'wrong', texts.wrong);
            for (const { file_id, error } of data.errors) this.mark([file_id], 'error', error);
            unlocked += data.unlocked.length;
            wrong += data.wrong_password.length;
          }
          if (!response.ok) {
            this.lockedError = typeof data.detail === 'string' ? data.detail : texts.error;
            break;
          }
        }
      } catch {
        this.lockedError = texts.error;
      } finally {
        this.mark(this.locked.filter(file => file.state === 'checking').map(file => file.id), '');
        this.lockedStatus = texts.result.replace('{unlocked}', unlocked).replace('{wrong}', wrong)
          .replace('{failed}', ids.length - unlocked - wrong);
        this.retrying = false;
      }
      if (unlocked) await this.loadEntries();
    },
  };
}
