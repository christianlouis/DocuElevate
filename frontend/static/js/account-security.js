// Second factor and passkeys of the own account (#1710). Every change asks for the password first.
function accountSecurity(texts) {
  const base = '/api/account/security';
  return {
    state: null, loading: true, busy: false, status: '', error: '',
    asking: '', target: null, password: '', name: '', code: '', setup: null, recovery: [],

    get canAddPasskey() {
      return Boolean(this.state?.passkeys_available && window.docuPasskey?.supported());
    },

    date(value) {
      if (!value) return texts.never;
      // The server stores UTC; a value without a zone means UTC as well.
      return new Date(/Z|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`).toLocaleDateString();
    },

    ask(what, target = null) {
      this.asking = what;
      this.target = target;
      this.password = '';
      this.error = '';
      this.status = '';
    },

    async call(path, body) {
      const init = { cache: 'no-store', headers: {} };
      if (body !== undefined) {
        init.method = 'POST';
        init.headers['Content-Type'] = 'application/json';
        init.headers['X-CSRF-Token'] = document.querySelector('meta[name="csrf-token"]')?.content || '';
        init.body = JSON.stringify(body);
      }
      const response = await fetch(base + path, init);
      const data = await response.json().catch(() => ({}));
      if (response.ok) return data;
      throw new Error(response.status === 429 ? 'too_many_attempts' : String(data.detail || ''));
    },

    /** Do *work* and show its error, in our words only. */
    async guard(work) {
      if (this.busy) return;
      this.busy = true;
      this.error = '';
      this.status = '';
      try {
        await work();
      } catch (error) {
        this.error = Object.hasOwn(texts, error.message) ? texts[error.message] : texts.failed;
      } finally {
        this.busy = false;
        // The message stands at the top; the form that caused it may be further down.
        if (this.error || this.status) this.$nextTick(() => this.$refs.messages.scrollIntoView({ block: 'nearest' }));
      }
    },

    async load() {
      await this.guard(async () => { this.state = await this.call(''); });
      this.loading = false;
    },

    async done(message) {
      this.ask('');
      this.state = await this.call('');
      this.status = message;
    },

    run() {
      const password = this.password;
      const steps = {
        start: async () => {
          this.setup = await this.call('/totp/start', { password });
          this.code = '';
          this.ask('');
        },
        off: async () => {
          await this.call('/totp/disable', { password });
          this.recovery = [];
          await this.done(texts.off);
        },
        codes: async () => {
          this.recovery = (await this.call('/recovery-codes', { password })).recovery_codes;
          await this.done('');
        },
        passkey: async () => {
          const options = await this.call('/passkeys/options', { password });
          // The person can cancel here; the browser reports that like any other refusal.
          const credential = await window.docuPasskey.create(options).catch(() => { throw new Error('not_accepted'); });
          await this.call('/passkeys', { credential, name: this.name });
          this.name = '';
          await this.done(texts.passkey_added);
        },
        remove: async () => {
          await this.call(`/passkeys/${this.target}/remove`, { password });
          await this.done(texts.passkey_removed);
        },
      };
      return this.guard(steps[this.asking]);
    },

    confirmCode() {
      return this.guard(async () => {
        this.recovery = (await this.call('/totp/confirm', { code: this.code })).recovery_codes;
        this.setup = null;
        await this.done(texts.on);
      });
    },

    copyCodes() {
      return this.guard(async () => {
        await navigator.clipboard.writeText(this.recovery.join('\n'));
        this.status = texts.copied;
      });
    },
  };
}
