// Own fonts for letters on /account/letters (#2060): list, upload, remove.
function letterFonts() {
  const url = '/api/letters/fonts';
  return {
    fonts: [], busy: false, error: '',

    init() {
      this.run(url, 'GET');
    },

    /** Returns whether it worked. The answer is always the list of fonts. */
    async run(address, method, body) {
      this.busy = true;
      this.error = '';
      try {
        const response = await fetch(address, { method, body, cache: 'no-store' });
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : this.$root.dataset.error);
        this.fonts = data;
        return true;
      } catch (problem) {
        this.error = problem instanceof TypeError || problem instanceof SyntaxError ? this.$root.dataset.error : problem.message;
        return false;
      } finally {
        this.busy = false;
      }
    },

    async upload(form) {
      if (this.busy) return;
      const body = new FormData(form);
      if (!body.get('bold')?.size) body.delete('bold');
      if (await this.run(url, 'POST', body)) form.reset();
    },

    remove(id) {
      return this.run(`${url}/${Number(id)}`, 'DELETE');
    },
  };
}
