// The picture of the own signature on /account/letters (#2061): upload, look, size, remove.
function letterSignature() {
  const url = '/api/letters/signature';
  return {
    stored: false, picture: '', width: 50, busy: false, error: '',

    init() {
      this.run('GET');
    },

    async run(method, options = {}) {
      this.busy = true;
      this.error = '';
      try {
        const response = await fetch(url, { method, cache: 'no-store', ...options });
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : this.$root.dataset.error);
        this.stored = data.stored;
        this.picture = data.picture || '';
        this.width = data.width_mm || 50;
      } catch (problem) {
        this.error = problem instanceof TypeError || problem instanceof SyntaxError ? this.$root.dataset.error : problem.message;
      } finally {
        this.busy = false;
      }
    },

    async upload(input) {
      if (!input.files.length) return;
      const body = new FormData();
      body.append('file', input.files[0]);
      await this.run('PUT', { body });
      input.value = '';
    },

    resize() {
      return this.run('PATCH', { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ width_mm: this.width }) });
    },

    remove() {
      return this.run('DELETE');
    },
  };
}
