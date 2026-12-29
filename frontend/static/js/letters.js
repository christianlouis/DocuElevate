// Printed letters: the access page (/account/letters) and the form that sends one document (/files/<id>/letter).
const letterLanguage = () => document.documentElement.lang || undefined;

function letterMoney(cents) {
  return new Intl.NumberFormat(letterLanguage(), { style: 'currency', currency: 'EUR' }).format(cents / 100);
}

// The text for a state; what goes out by e-mail has some of its own.
function letterState(texts, letter) {
  return (letter.delivery !== 'print' && texts[`mail_${letter.status}`]) || texts[letter.status] || '';
}

// Answers of the server; an Error carries the text for the person when the server gave one.
async function letterCall(method, path, body) {
  const options = { method, cache: 'no-store' };
  if (body) {
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    const problem = new Error('refused');
    problem.text = typeof data.detail === 'string' ? data.detail : '';
    throw problem;
  }
  return data;
}

function letterAccount() {
  return {
    connected: false, loaded: false, busy: false, letters: [], status: '', error: '', credit: '', problem: '',
    own: { name: '', street: '', zip: '', city: '' },
    form: { username: '', live: false, sender: { name: '', street: '', zip: '', city: '' } },

    async init() {
      await this.run(async () => {
        const [own, account, letters] = await Promise.all([
          letterCall('GET', '/api/letters/address'), letterCall('GET', '/api/letters/account'), letterCall('GET', '/api/letters'),
        ]);
        this.own = own.address;
        this.form.sender = { ...own.address };
        this.show(account);
        this.letters = letters;
        this.loaded = true;
      });
    },

    show(account) {
      this.connected = account.connected === true;
      this.problem = account.problem || '';
      this.credit = Number.isInteger(account.balance_cents)
        ? this.$refs.messages.dataset.credit.replace('{amount}', letterMoney(account.balance_cents)) : '';
      if (this.connected) {
        this.form = { username: account.username, live: account.live, sender: { ...account.sender } };
      }
    },

    async run(action) {
      if (this.busy) return;
      this.busy = true;
      this.error = this.status = '';
      try {
        await action();
      } catch (problem) {
        this.error = problem.text || this.$refs.messages.dataset.error;
      } finally {
        this.busy = false;
      }
    },

    async save() {
      await this.run(async () => {
        const body = { ...this.form };
        if (this.$refs.key.value) body.apikey = this.$refs.key.value;
        this.show(await letterCall('PUT', '/api/letters/account', body));
        this.$refs.key.value = '';
        this.status = this.$refs.messages.dataset.saved;
      });
    },

    async saveOwn() {
      await this.run(async () => {
        this.own = (await letterCall('PUT', '/api/letters/address', this.own)).address;
        this.status = this.$refs.messages.dataset.own;
      });
    },

    async disconnect() {
      await this.run(async () => {
        await letterCall('DELETE', '/api/letters/account');
        this.show({ connected: false });
        this.form.live = false;
        this.status = this.$refs.messages.dataset.removed;
      });
    },

    async cancel(letter) {
      await this.run(async () => {
        const changed = await letterCall('POST', `/api/letters/${letter.id}/cancel`);
        this.letters = this.letters.map((one) => (one.id === changed.id ? changed : one));
        const words = this.$refs.messages.dataset;
        if (changed.status !== 'cancelled') this.status = words.partly;
        else this.status = changed.delivery === 'print' ? words.cancelled : words.mailCancelled;
      });
    },

    state(letter) {
      return letterState(JSON.parse(this.$refs.words.dataset.states), letter);
    },

    way(letter) {
      return JSON.parse(this.$refs.words.dataset.ways)[letter.delivery] || '';
    },

    problemOf(letter) {
      return JSON.parse(this.$refs.words.dataset.errors)[letter.error] || '';
    },

    details(letter) {
      const cents = letter.charged_cents ?? letter.price_cents;
      return [
        letter.sent_at ? new Intl.DateTimeFormat(letterLanguage(), { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(letter.sent_at)) : '',
        this.$refs.messages.dataset.pages.replace('{count}', letter.pages),
        !letter.test && Number.isInteger(cents) ? letterMoney(cents) : '',
      ].filter(Boolean).join(' · ');
    },
  };
}

function letterForm(fileId) {
  return {
    step: 'address', busy: false, error: '', letter: null, result: '', sent: false, waiting: false,
    form: {
      recipient: { name: '', extra: '', street: '', zip: '', city: '', country: '' },
      cover: true, color: false, duplex: true, registered: '', delivery: 'print', email: '', attachment: '',
    },

    init() {
      const written = JSON.parse(this.$root.dataset.recipient || '{}');
      if (!written.name) return;
      Object.assign(this.form.recipient, written);
      this.printed = JSON.stringify(this.form.recipient);
      this.form.cover = false; // the address is on the letter itself
    },

    byMail() {
      return this.form.delivery !== 'print';
    },

    onPaper() {
      return this.form.delivery !== 'maildirect';
    },

    // An address that is printed on the letter was checked while the letter was written.
    async addressFits() {
      const { recipient } = this.form;
      if (!this.onPaper() || JSON.stringify(recipient) === this.printed) return true;
      return window.addressCheck.passes(recipient, {
        take: (suggestion) => {
          Object.assign(recipient, suggestion);
          this.prepare();
        },
        keep: () => this.prepare(),
      });
    },

    async prepare() {
      if (this.busy) return;
      this.busy = true;
      this.error = '';
      try {
        if (!(await this.addressFits())) return;
        this.letter = await letterCall('POST', `/api/files/${fileId}/letters`, {
          ...this.form, recipient: this.onPaper() ? this.form.recipient : null,
        });
        this.step = 'check';
        this.$nextTick(() => this.$refs.send.focus());
      } catch (problem) {
        this.error = problem.text || this.$refs.messages.dataset.error;
      } finally {
        this.busy = false;
      }
    },

    sheets() {
      return this.$refs.messages.dataset.sheets.replace('{count}', this.letter.sheets);
    },

    attached() {
      return this.$refs.messages.dataset.attachment.replace('{name}', () => this.letter.attachment);
    },

    sendLabel() {
      return this.$refs.messages.dataset.send.replace('{price}', letterMoney(this.letter.price_cents));
    },

    back() {
      this.step = 'address';
      this.error = '';
    },

    async send() {
      if (this.busy) return;
      this.busy = true;
      this.error = '';
      try {
        const sent = await letterCall('POST', `/api/letters/${this.letter.id}/send`);
        this.sent = !sent.test && ['accepted', 'held', 'sent', 'unclear'].includes(sent.status);
        const texts = JSON.parse(this.$refs.done.dataset.states);
        this.finish(texts[sent.error] || letterState(texts, sent));
      } catch (problem) {
        if (problem.text) {
          this.back();
          this.error = problem.text;
        } else {
          // No answer from DocuElevate: the letter may be on its way. The list knows, a second try could cost twice.
          this.finish(this.$refs.messages.dataset.lost);
        }
      } finally {
        this.busy = false;
      }
    },

    // Only on request: remind the person when no reply has arrived by that day.
    async wait(until) {
      if (this.busy) return;
      this.busy = true;
      this.error = '';
      try {
        await letterCall('POST', `/api/files/${fileId}/matter/wait`, { until });
        this.waiting = true;
      } catch (problem) {
        this.error = this.$refs.messages.dataset.error;
      } finally {
        this.busy = false;
      }
    },

    finish(text) {
      this.result = text;
      this.step = 'done';
      this.$nextTick(() => this.$refs.done.focus());
    },
  };
}
