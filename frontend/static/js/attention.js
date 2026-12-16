// IDs in this component come only from the signed-in user's rendered list.
function attentionList(total, shown) {
  return {
    total, shown, atTop: 0, unlockResult: '',
    remove(count) {
      this.total -= count;
      this.shown -= count;
      this.$refs.heading.querySelector('header p').textContent =
        this.$refs.heading.dataset.subtitle.replace('{count}', this.total);
    },
  };
}

function attentionGroup(ids, retryOptions) {
  return {
    ids, busy: false, confirmation: null, errors: {}, groupError: '',
    get retryable() {
      return this.ids.filter(id => retryOptions[id]);
    },
    get canStepUp() {
      return this.ids.some(id => retryOptions[id] === 'next');
    },
    retry(id, qualityLevel) {
      return this.submit('reprocess', [id], id, qualityLevel ? { quality_level: qualityLevel } : undefined);
    },
    retryAll(stepUp) {
      if (stepUp && !this.canStepUp) return;
      const targets = this.retryable.filter(id => !stepUp || retryOptions[id] !== 'own');
      return this.submit('bulk-reprocess', targets, 0, { file_ids: targets, step_up: stepUp });
    },
    confirmDelete(targets, row = 0) {
      this.confirmation = { targets, row };
    },
    async unlock(ids, batch = false, trySaved = false) {
      const form = this.$refs.unlockForm;
      if (this.busy || (!trySaved && !form.reportValidity())) return;
      this.busy = true;
      this.confirmation = null;
      this.groupError = this.unlockResult = '';
      this.errors = {};
      try {
        const data = await submitPdfPassword(form, ids.slice(0, 200), batch, trySaved);
        const done = new Set(batch ? data.unlocked : [data.file_id]);
        const wrong = data.wrong_password || [];
        this.ids = this.ids.filter(id => !done.has(id));
        this.remove(done.size);
        this.unlockResult = batch
          ? form.dataset.result.replace('{unlocked}', done.size).replace('{wrong}', wrong.length)
          : form.dataset.queued;
        if (data.warning) this.unlockResult += ' ' + data.warning;
        this.groupError = data.detail || '';
        for (const id of wrong) this.errors[id] = form.dataset.wrong;
        for (const failure of data.errors || []) {
          if (failure.error !== this.groupError) this.errors[failure.file_id] = failure.error;
        }
      } catch (error) {
        const message = error instanceof TypeError || error instanceof SyntaxError ? form.dataset.error : error.message;
        if (batch) this.groupError = message;
        else this.errors[ids[0]] = message;
      } finally {
        this.busy = false;
      }
    },
    async submit(action, targets, row = 0, body) {
      if (this.busy || !targets.length) return;
      this.busy = true;
      this.confirmation = null;
      this.groupError = '';
      this.errors = {};
      const bulk = action.startsWith('bulk-');
      const path = bulk ? action : targets[0] + (action === 'delete' ? '' : '/reprocess');
      const options = { method: action === 'delete' ? 'DELETE' : 'POST' };
      if (bulk || body) {
        options.headers = { 'Content-Type': 'application/json' };
        if (bulk) options.headers['X-DocuElevate-Work-List'] = '1';
        options.body = JSON.stringify(body || targets);
      }
      if (action === 'bulk-reprocess') this.atTop = 0;
      const fallback = this.$refs.list.dataset.error;
      try {
        const response = await fetch('/api/files/' + path, options);
        const data = await response.json();
        if (!response.ok) {
          throw new Error(typeof data.detail === 'string' ? data.detail : data.error || fallback);
        }
        if (body?.step_up) this.atTop = data.at_top?.length || 0;
        const done = new Set(bulk ? (data.deleted_ids || data.processed_files?.map(file => file.file_id)) : targets);
        const before = this.ids.length;
        this.ids = this.ids.filter(id => !done.has(id));
        this.remove(before - this.ids.length);
        for (const id of targets) {
          if (!done.has(id)) {
            this.errors[id] = data.errors?.find(item => item.file_id === id)?.error || fallback;
          }
        }
      } catch (error) {
        const message = error instanceof TypeError || error instanceof SyntaxError ? fallback : error.message;
        if (row) this.errors[row] = message;
        else this.groupError = message;
      } finally {
        this.busy = false;
      }
    },
    deleteConfirmed() {
      const { targets, row } = this.confirmation;
      return this.submit(row && row === targets[0] ? 'delete' : 'bulk-delete', targets, row);
    },
  };
}

function attentionRow(id, copies) {
  const all = [id, ...copies];
  return {
    first() {
      return all.find(item => this.ids.includes(item));
    },
    remainingCopies() {
      return all.filter(item => this.ids.includes(item)).slice(1);
    },
    errorText() {
      return all.map(item => this.errors[item]).filter(Boolean).join(' · ');
    },
  };
}
