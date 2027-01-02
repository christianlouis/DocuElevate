// The API may still return the previous status until a worker picks up the task.
function fileSummary(fileId, initialStatus) {
  const url = '/api/files/' + fileId;
  const interval = 5000;
  const budget = 5 * 60 * 1000;
  let timer;
  let deadline;
  let controller;

  return {
    editing: false,
    busy: false,
    queued: false,
    timedOut: false,
    failed: false,
    unlockError: '',
    unlockWarning: '',
    restoreError: '',

    destroy() {
      clearTimeout(timer);
      clearTimeout(deadline);
      controller?.abort();
    },

    async queue(action, qualityLevel, convertContent) {
      if (this.busy) return;
      this.busy = true;
      this.failed = this.timedOut = false;
      this.unlockError = '';
      try {
        const options = { method: 'POST' };
        if (qualityLevel || convertContent) {
          options.headers = { 'Content-Type': 'application/json' };
          options.body = JSON.stringify(convertContent ? { convert_content: true } : { quality_level: qualityLevel });
        }
        const response = await fetch(url + '/' + action, options);
        if (!response.ok) throw new Error();
        const result = await response.json();
        this.queued = true;
        this.watch(result.task_id);
      } catch {
        this.failed = true;
        this.busy = false;
      }
    },

    async unlock(trySaved = false, guess = false) {
      if (this.busy) return;
      const form = this.$refs.unlockForm;
      this.busy = true;
      this.failed = this.timedOut = false;
      this.unlockError = '';
      try {
        const result = await submitPdfPassword(form, [fileId], false, trySaved, guess);
        this.unlockWarning = result.warning || '';
        this.queued = true;
        this.watch(result.task_id);
      } catch (error) {
        this.unlockError = error instanceof TypeError || error instanceof SyntaxError ? form.dataset.error : error.message;
        this.busy = false;
      }
    },

    sendAgain(step) {
      return this.queue('retry-subtask?' + new URLSearchParams({ subtask_name: step }));
    },

    watch(taskId) {
      const end = Date.now() + budget;
      let started = false;
      controller = new AbortController();
      const stop = () => {
        this.destroy();
        this.queued = this.busy = false;
        this.timedOut = true;
      };
      const poll = async () => {
        if (Date.now() >= end) return stop();
        try {
          const response = await fetch(url, { signal: controller.signal, cache: 'no-store' });
          if (!response.ok) throw new Error();
          const data = await response.json();
          const state = data.processing_status.status;
          if (state === 'pending' || state === 'processing') {
            started = true;
          } else if (started || state !== initialStatus || data.logs.some(log => log.task_id === taskId)) {
            this.destroy();
            window.location.reload();
            return;
          }
        } catch {
          // A temporary connection failure does not invalidate the queued task.
        }
        if (!controller.signal.aborted) timer = setTimeout(poll, interval);
      };
      deadline = setTimeout(stop, budget);
      timer = setTimeout(poll, interval);
    },

    async restoreSuperseded(failedMessage) {
      if (this.busy) return;
      this.busy = true;
      this.restoreError = '';
      try {
        const response = await fetch(url + '/restore-superseded', { method: 'POST' });
        if (!response.ok) throw new Error();
        window.location.reload();
      } catch {
        this.restoreError = failedMessage;
        this.busy = false;
      }
    },

    async remove(message) {
      if (this.busy || !window.confirm(message)) return;
      this.busy = true;
      this.failed = this.timedOut = false;
      try {
        const response = await fetch(url, { method: 'DELETE' });
        if (!response.ok) throw new Error();
        window.location.assign(document.querySelector('a[data-list-return]')?.href || '/files');
      } catch {
        this.failed = true;
        this.busy = false;
      }
    },
  };
}
