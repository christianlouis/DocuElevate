// The senders of own letters on /account/letters (#2058): list, add, change, remove.
function letterSenders() {
  const url = '/api/letters/senders';
  const empty = {
    id: null, label: '', name: '', extra: '', street: '', zip: '', city: '', phone: '', email: '',
    closing: '', under_name: '', signature: 'none', look: '', is_default: false,
  };
  /** A look as text that is the same whatever the order of its parts. */
  const key = (look) => (look ? JSON.stringify(Object.keys(look).sort().map((name) => [name, look[name]])) : '');
  return {
    senders: [], form: null, looks: [], busy: false, error: '', status: '',

    async init() {
      this.looks = JSON.parse(this.$root.dataset.looks).map((one) => ({ ...one, key: key(one.look) }));
      await this.run(url, 'GET');
      if (!this.senders.length) this.edit(null, false); // somebody may already be typing further down
    },

    /** Returns whether it worked. The answer is always the list of senders. */
    async run(address, method, body) {
      if (this.busy) return false;
      this.busy = true;
      this.error = '';
      this.status = '';
      try {
        const options = { method, cache: 'no-store' };
        if (body) Object.assign(options, { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        const response = await fetch(address, options);
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : this.$root.dataset.error);
        this.senders = data;
        return true;
      } catch (problem) {
        this.error = problem instanceof TypeError || problem instanceof SyntaxError ? this.$root.dataset.error : problem.message;
        return false;
      } finally {
        this.busy = false;
      }
    },

    line(one) {
      return [one.name, one.extra, one.street, `${one.zip} ${one.city}`.trim()].filter(Boolean).join(', ');
    },

    edit(one, focus = true) {
      const look = key(one?.look);
      // An own look that is in no list stays, under its name.
      if (look && !this.looks.some((other) => other.key === look)) {
        this.looks.push({ label: one.look.name || this.$root.dataset.ownLook, look: one.look, key: look });
      }
      this.form = one ? { ...one, look } : { ...empty };
      if (focus) this.$nextTick(() => this.$root.querySelector('form [name="name"]')?.focus());
    },

    async save() {
      const { id, look, ...values } = this.form;
      values.look = this.looks.find((one) => one.key === look)?.look || null;
      const worked = await this.run(id ? `${url}/${Number(id)}` : url, id ? 'PATCH' : 'POST', values);
      if (!worked) return;
      this.form = null;
      this.status = this.$root.dataset.saved;
    },

    remove(one) {
      if (window.confirm(this.$root.dataset.remove.replace('{name}', one.label || one.name))) this.run(`${url}/${Number(one.id)}`, 'DELETE');
    },
  };
}
