// Check visible rows first. A long work list should not open hundreds of requests at once.
let deliveryOptionQueue = Promise.resolve();

function deliveryGroup(destination, ids, activity) {
  let observer;
  const choices = ['shrink', 'split', 'link'];
  return {
    options: {},
    finished: {},
    failed: [],
    sending: false,

    init() {
      if (!('IntersectionObserver' in window)) return;
      const rows = this.$root.querySelectorAll('[data-size-id]');
      if (!rows.length) return;
      observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          observer.unobserve(entry.target);
          this.check(Number(entry.target.dataset.sizeId));
        }
      });
      rows.forEach(row => observer.observe(row));
    },

    destroy() {
      observer?.disconnect();
    },

    targets(id) {
      return (id ? [id] : ids).filter(value => !this.finished[value]);
    },

    check(id) {
      for (const fileId of this.targets(id)) {
        if (this.options[fileId] !== undefined && this.options[fileId] !== false) continue;
        this.options[fileId] = null;
        deliveryOptionQueue = deliveryOptionQueue.then(async () => {
          try {
            const query = new URLSearchParams({ destination });
            const response = await fetch('/api/files/' + fileId + '/delivery-options?' + query);
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (!Array.isArray(data.modes)) throw new Error();
            this.options[fileId] = choices.filter(mode => data.modes.includes(mode));
          } catch {
            this.options[fileId] = false;
          }
        });
      }
    },

    optionState(id) {
      const options = this.targets(id).map(value => this.options[value]);
      if (options.includes(undefined)) return 'unchecked';
      if (options.includes(null)) return 'loading';
      if (options.includes(false)) return 'failed';
      return choices.some(mode => this.supports(mode, id)) ? 'ready' : 'none';
    },

    supports(mode, id) {
      const targets = this.targets(id);
      return targets.length > 0 && targets.every(value => this.options[value]?.includes?.(mode));
    },

    async post(path, body) {
      const response = await fetch('/api/files/' + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error();
      return response.json();
    },

    async submit(action, id) {
      const selected = this.targets(id);
      if (activity.busy || !selected.length) return;
      if (action === 'skip' && !window.confirm(this.$root.dataset.confirm.replace('{count}', selected.length))) return;
      if (choices.includes(action) && !this.supports(action, id)) return;
      activity.busy = this.sending = true;
      this.failed = this.failed.filter(value => !selected.includes(value));
      const completed = new Set();
      try {
        if (choices.includes(action)) {
          // The override API reserves one document at a time. Never fall back to another mode.
          for (const fileId of selected) {
            try {
              const result = await this.post(fileId + '/redeliver', { destination, mode: action });
              if (result.file_id === fileId && result.subtask_name === destination && result.task_id) {
                completed.add(fileId);
              }
            } catch {
              // Keep processing the rest of the group, with the failed row available for a retry.
            }
          }
        } else if (action === 'skip') {
          const result = await this.post('skip-delivery', { destination, file_ids: selected });
          for (const fileId of result.skipped_ids) completed.add(fileId);
        } else if (action === 'retry') {
          const result = await this.post('bulk-redeliver', { destination, file_ids: selected });
          for (const row of result.queued) {
            if (row.destination === destination && row.task_id) completed.add(row.file_id);
          }
        }
      } catch {
        // A missing acknowledgement is not proof of success. Keep those rows visible.
      } finally {
        for (const fileId of selected) {
          if (completed.has(fileId)) this.finished[fileId] = action === 'skip' ? 'skipped' : 'queued';
          else this.failed.push(fileId);
        }
        activity.busy = this.sending = false;
      }
      if (!this.failed.length) window.location.reload();
    },
  };
}
