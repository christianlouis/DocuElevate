/* Rules in the person's own words: understand, check, store, and correct them at a letter (/account/rules). */
function assignmentRules() {
  const read = (id) => JSON.parse(document.getElementById(id).textContent);
  const state = read('rules-state');
  const copy = (value) => JSON.parse(JSON.stringify(value));
  let last = 0;
  return {
    labels: read('rules-labels'),
    rules: state.rules, targets: state.targets, ai: state.ai, letter: state.letter,
    drafts: [], text: '', correction: '', correcting: '', left: '', busy: false, status: '', error: '',

    async call(method, path, body) {
      const headers = { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '' };
      if (body !== undefined) headers['Content-Type'] = 'application/json';
      const response = await fetch('/api' + path, {
        method, headers, credentials: 'same-origin', body: body === undefined ? undefined : JSON.stringify(body),
      });
      const data = response.status === 204 ? null : await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : this.labels.failed);
      return data;
    },
    /* Run one step at a time; a failure is shown at the draft it belongs to, or at the top. */
    async run(step, draft) {
      if (this.busy) return;
      this.busy = true; this.status = ''; this.error = '';
      if (draft) draft.error = '';
      try {
        await step();
      } catch (e) {
        const text = e instanceof TypeError ? this.labels.failed : e.message;
        if (draft) draft.error = text; else this.error = text;
      } finally {
        this.busy = false;
      }
    },

    // ---- words
    fill(text, values) {
      return Object.entries(values).reduce((all, [key, value]) => all.replaceAll('__' + key + '__', () => value), text || '');
    },
    nameOf(key) { return this.targets.find((one) => one.key === key)?.name || this.labels.gone; },
    isMember(key) { return this.targets.some((one) => one.key === key && one.kind === 'member'); },
    targetName(target) { return this.fill(this.labels['target_' + target.kind], { name: target.name }); },
    part(one) { return this.fill(this.labels['says_' + one.kind], { value: one.value }); },
    lineOf(one) { return [one.title || '#' + one.id, one.sender].filter(Boolean).join(', '); },
    describe(rule) {
      const any = rule.conditions.any.map((group) => group.map((one) => this.part(one)).join(' ' + this.labels.and + ' '));
      const not = rule.conditions.except.map((one) => this.part(one));
      const text = this.fill(this.labels['line_' + rule.action], {
        when: any.join(' ' + this.labels.or + ' '), target: this.nameOf(rule.target),
      });
      return not.length ? text + ' ' + this.fill(this.labels.line_except, { value: not.join(' ' + this.labels.or + ' ') }) : text;
    },
    ruleLine(one) {
      const rule = this.rules.find((other) => other.id === one.rule_id);
      return rule ? this.describe(rule) : one.sentence;
    },
    because(one) {
      return this.fill(this.labels.because, { value: one.reasons.map((it) => this.part(it)).join(' ' + this.labels.and + ' ') });
    },
    otherCause(one) {
      const key = 'cause_' + one.cause + (one.cause === 'project_mark' && !one.values.length ? '_plain' : '');
      return this.fill(this.labels[key], { target: one.target, value: one.values.join(', ') });
    },
    aboutByRules() {
      const names = this.letter.answer === null ? this.letter.about.map((one) => one.name).join(', ') : '';
      return names ? this.fill(this.labels.by_rules, { value: names }) : this.labels.by_rules_none;
    },
    counts(rule) {
      const text = this.fill(this.labels.count, { value: rule.letters });
      const wrong = rule.wrong ? ' ' + this.fill(this.labels.count_wrong, { value: rule.wrong }) : '';
      return (rule.enabled ? '' : this.labels.is_off + ' ') + text + wrong;
    },
    previewLine(draft) {
      const found = draft.preview;
      if (!found) return '';
      return this.fill(found.more ? this.labels.preview_more : this.labels.preview, { value: found.count });
    },
    effect(one, at) {
      const parts = at === 0 ? [this.labels.best] : [];
      const kind = one.rule_id ? 'change' : 'new';
      parts.push(this.fill(this.labels['effect_' + kind + (one.letters ? '' : '_none')], { value: one.letters }));
      if (one.solved > 1) parts.push(this.fill(this.labels.solves, { value: one.solved }));
      return parts.join(' ');
    },

    // ---- one letter
    wrongRules() {
      return this.letter ? this.letter.rules.filter((one) => one.state === 'wrong' && this.rules.some((r) => r.id === one.rule_id)) : [];
    },
    proposals() { return this.letter ? [...this.letter.changes, ...this.letter.new_rules] : []; },
    async reloadRules() {
      const { rules, targets } = await this.call('GET', '/assignment-rules');
      this.rules = rules;
      this.targets = targets;
    },
    async reload() {
      await this.reloadRules();
      if (this.letter) Object.assign(this.letter, await this.call('GET', '/files/' + this.letter.id + '/assignment'));
    },
    judge(one) {
      return this.run(async () => {
        const wrong = one.state !== 'wrong';
        const path = '/files/' + this.letter.id + '/assignment/wrong';
        Object.assign(this.letter, await this.call('POST', path, { rule_id: one.rule_id, wrong }));
        if (wrong) this.correcting = one.rule_id;
        await this.reloadRules();
        this.status = wrong ? this.labels.marked : this.labels.unmarked;
      });
    },
    say(value) {
      return this.run(async () => {
        const target = value === '?' ? null : value;
        Object.assign(this.letter, await this.call('PUT', '/files/' + this.letter.id + '/assignment', { target }));
        await this.reloadRules();
        this.status = this.labels.said;
      });
    },
    take(one) {
      const old = this.rules.find((rule) => rule.id === one.rule_id);
      return this.run(async () => {
        const body = { sentence: old?.sentence || '', conditions: one.conditions, action: one.action, target: one.target };
        await this.call(old ? 'PUT' : 'POST', '/assignment-rules' + (old ? '/' + old.id : ''), body);
        await this.reload();
        this.status = this.labels.learned;
      });
    },

    // ---- drafts
    open(one) {
      const old = this.rules.find((rule) => rule.id === one.rule_id);
      const draft = {
        key: ++last, rule_id: old ? old.id : null, sentence: one.sentence || old?.sentence || '',
        any: copy(one.conditions.any), except: copy(one.conditions.except), enabled: old ? old.enabled : true,
        action: one.action, target: one.target, wanted: one.wanted || '', existing: false, preview: null, error: '',
      };
      this.drafts = [...this.drafts.filter((other) => !old || other.rule_id !== old.id), draft];
      const mine = this.drafts[this.drafts.length - 1];
      this.count(mine);
      this.$nextTick(() => { document.getElementById('drafts').scrollIntoView({ block: 'start' }); document.getElementById('drafts').focus({ preventScroll: true }); });
    },
    blank() { this.open({ conditions: { any: [[{ kind: 'recipient', value: '' }]], except: [] }, action: 'about', target: '' }); },
    edit(rule) { this.open({ ...rule, rule_id: rule.id }); },
    close(draft) { this.drafts = this.drafts.filter((one) => one.key !== draft.key); },
    drop(draft, g, c) {
      draft.any[g].splice(c, 1);
      if (!draft.any[g].length) draft.any.splice(g, 1);
      if (!draft.any.length) draft.any.push([{ kind: 'recipient', value: '' }]);
    },
    retarget(draft) { draft.action = this.isMember(draft.target) ? '' : 'about'; },
    conditions(draft) {
      const filled = (list) => list.filter((one) => one.value.trim());
      return { any: draft.any.map(filled).filter((group) => group.length), except: filled(draft.except) };
    },
    ready(draft) { return Boolean(draft.target && draft.action && this.conditions(draft).any.length); },
    changed(draft) {
      clearTimeout(draft.timer);
      draft.timer = setTimeout(() => this.count(draft), 500);
    },
    async count(draft) {
      const conditions = this.conditions(draft);
      const asked = draft.asked = (draft.asked || 0) + 1;
      let found = null, error = '';
      if (conditions.any.length) {
        try { found = await this.call('POST', '/assignment-rules/preview', { conditions }); } catch (e) { error = e instanceof TypeError ? this.labels.failed : e.message; }
      }
      if (draft.asked === asked) { draft.preview = found; draft.error = error; }
    },
    understand(correcting) {
      return this.run(async () => {
        const body = correcting
          ? { text: this.correction, rule_id: Number(this.correcting || this.wrongRules()[0].rule_id), file_id: this.letter.id }
          : { text: this.text };
        this.left = '';
        const found = await this.call('POST', '/assignment-rules/understand', body);
        found.rules.forEach((one) => this.open(one));
        this.left = found.left;
      });
    },
    save(draft) {
      return this.run(async () => {
        const { rule_id: id, sentence, action, target, enabled } = draft;
        const existing = action === 'address' && draft.existing;
        const body = { sentence, action, target, enabled, existing, conditions: this.conditions(draft) };
        await this.call(id ? 'PUT' : 'POST', '/assignment-rules' + (id ? '/' + id : ''), body);
        this.close(draft);
        if (!this.drafts.length) { this.text = ''; this.correction = ''; }
        await this.reload();
        this.status = this.labels.saved;
      }, draft);
    },

    // ---- stored rules
    toggle(rule) {
      return this.run(async () => {
        const { sentence, conditions, action, target } = rule;
        await this.call('PUT', '/assignment-rules/' + rule.id, { sentence, conditions, action, target, enabled: !rule.enabled });
        await this.reload();
      });
    },
    remove(rule) {
      if (!window.confirm(this.fill(this.labels.confirm_delete, { value: this.describe(rule) }))) return undefined;
      return this.run(async () => {
        await this.call('DELETE', '/assignment-rules/' + rule.id);
        this.drafts = this.drafts.filter((one) => one.rule_id !== rule.id);
        await this.reload();
        this.status = this.labels.deleted;
      });
    },
    letters(rule) {
      if (rule.shown) { rule.shown = null; return undefined; }
      return this.run(async () => { rule.shown = await this.call('GET', '/assignment-rules/' + rule.id + '/letters'); });
    },
  };
}
