const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const saved = { id: 8, label: '<b>Bank</b>', created_at: '2026-02-01', last_used_at: null, use_count: 0 };

function page(...responses) {
  const calls = [];
  const context = vm.createContext({
    document: { documentElement: { lang: 'en' } },
    CustomEvent: class { constructor(type) { this.type = type; } },
    async fetch(url, { method, body, cache }) {
      calls.push({ url, method, body: body && JSON.parse(body), cache });
      const [status, data] = responses.shift();
      return { status, ok: status < 400, json: async () => data };
    },
  });
  for (const name of ['pdf-passwords', 'pdf-unlock', 'file-summary', 'attention']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, name + '.js'), 'utf8'), context);
  }
  return { context, calls };
}

function unlockForm(password = '', label = '', selected = '') {
  const fields = {
    'input[type="password"]': { value: password, dispatchEvent(event) { this.event = event.type; } },
    '[data-save-as]': label ? { value: label } : null,
    select: { value: selected },
  };
  return {
    dataset: { wrong: 'Wrong', queued: 'Queued', result: '{unlocked} unlocked, {wrong} left' },
    querySelector: key => fields[key],
    reportValidity: () => Boolean(password || selected),
    input: fields['input[type="password"]'],
  };
}

test('account uses the caller endpoint and retains only public fields across all actions', async () => {
  const entry = { ...saved, label: 'Insurance' };
  const { context, calls } = page([200, []], [201, { ...saved, password: 'synthetic' }], [200, entry], [204]);
  const account = context.pdfPasswords();
  account.$nextTick = () => {};
  account.$refs = {
    messages: { dataset: { never: 'Never', deleted: 'Deleted' } },
    label: { value: '  <b>Bank</b> ' }, password: { value: 'synthetic' },
  };
  await account.init();
  assert.equal(calls[0].url, '/api/pdf-passwords');
  assert.equal(calls[0].cache, 'no-store');
  const creating = account.add();
  assert.equal(account.$refs.password.value, '');
  await creating;
  assert.deepEqual(calls[1].body, { label: saved.label, password: 'synthetic' });
  assert.equal(JSON.stringify(account).includes('synthetic'), false);
  assert.equal(account.entries[0].label, saved.label);
  assert.equal(account.date(account.entries[0].last_used_at), 'Never');
  account.draft = entry.label;
  await account.rename(saved.id);
  assert.equal(calls[2].method, 'PATCH');
  assert.equal(calls[2].url, '/api/pdf-passwords/8');
  assert.deepEqual(calls[2].body, { label: entry.label });
  assert.equal(account.entries[0].label, entry.label);
  await account.change('DELETE', saved.id);
  assert.equal(calls[3].method, 'DELETE');
  assert.equal(calls[3].body, undefined);
  assert.equal(account.entries.length, 0);
  assert.equal(account.status, 'Deleted');
});

test('duplicate label keeps the form usable without retaining the password', async () => {
  const { context } = page([409, { detail: 'Duplicate' }]);
  const account = context.pdfPasswords();
  account.$refs = { messages: { dataset: {} }, label: { value: 'Bank' }, password: { value: 'synthetic' } };
  await account.add();
  assert.equal(account.error, 'Duplicate');
  assert.equal(account.busy, false);
  assert.equal(account.$refs.password.value, '');
  assert.equal(account.$refs.label.value, 'Bank');
});

test('saving requires opt-in and a successful unlock; credential is cleared before a response', async () => {
  const { context, calls } = page([422, { detail: 'Incorrect' }], [200, { file_id: 3 }]);
  const once = unlockForm('synthetic');
  const pending = context.submitPdfPassword(once, [3], false);
  assert.equal(once.input.value, '');
  await assert.rejects(pending, /Incorrect/);
  assert.deepEqual(calls[0].body, { password: 'synthetic' });
  assert.equal(once.input.event, undefined);
  const save = unlockForm('synthetic', ' Bank ');
  await context.submitPdfPassword(save, [3], false);
  assert.deepEqual(calls[1].body, { password: 'synthetic', save_as: 'Bank' });
  assert.equal(save.input.event, 'pdf-password-saved');
});

test('editor form with no saved-password selector still unlocks manually', async () => {
  const { context, calls } = page([200, { file_id: 3 }]);
  const form = unlockForm('synthetic');
  form.querySelector = key => key === 'input[type="password"]' ? form.input : null;
  await context.submitPdfPassword(form, [3], false);
  assert.equal(form.input.value, '');
  assert.deepEqual(calls[0].body, { password: 'synthetic' });
});

test('saved choices submit only the ID or the explicit try-all flag, never form contents', async () => {
  const { context, calls } = page([200, [saved]], [200, { file_id: 3 }], [200, { file_id: 3 }]);
  const choices = context.pdfUnlockChoices();
  await choices.init();
  assert.equal(choices.entries[0].label, saved.label);
  const form = unlockForm('unused', 'ignored', '8');
  await context.submitPdfPassword(form, [3], false);
  assert.deepEqual(calls[1].body, { password_id: 8 });
  const summary = context.fileSummary(3, 'failed');
  summary.$refs = { unlockForm: form };
  summary.watch = () => {};
  await summary.unlock(true);
  assert.equal(calls[2].url, '/api/files/3/unlock');
  assert.deepEqual(calls[2].body, { try_saved: true });
  assert.equal(summary.queued, true);
});

test('one-click batch can return partial results with rate limit and retain remaining documents', async () => {
  const { context, calls } = page([429, { unlocked: [3], wrong_password: [4], detail: 'Retry later' }]);
  const group = context.attentionGroup([3, 4, 5]);
  group.$refs = { unlockForm: unlockForm() };
  group.remove = count => assert.equal(count, 1);
  await group.unlock(group.ids, true, true);
  assert.equal(calls[0].url, '/api/files/unlock-batch');
  assert.deepEqual(calls[0].body, { try_saved: true, file_ids: [3, 4, 5] });
  assert.deepEqual(group.ids, [4, 5]);
  assert.equal(group.errors[4], 'Wrong');
  assert.equal(group.groupError, 'Retry later');
  assert.equal(group.unlockResult, '1 unlocked, 1 left');
});

test('saving failure stays visible after successful batch unlock and does not refresh choices', async () => {
  const { context, calls } = page([200, { unlocked: [3], warning: 'Could not save' }]);
  const group = context.attentionGroup([3]);
  const form = unlockForm('synthetic', 'Bank');
  group.$refs = { unlockForm: form };
  group.remove = () => {};
  await group.unlock(group.ids, true);
  assert.deepEqual(calls[0].body, { password: 'synthetic', save_as: 'Bank', file_ids: [3] });
  assert.equal(group.unlockResult, '1 unlocked, 0 left Could not save');
  assert.equal(form.input.event, undefined);
});
