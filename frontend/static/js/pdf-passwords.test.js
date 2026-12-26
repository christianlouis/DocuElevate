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

function unlockForm(password = '', label = null, selected = '') {
  const fields = {
    'input[type="password"]': { value: password, dispatchEvent(event) { this.event = event.type; } },
    '[data-save-as]': label !== null ? { value: label } : null,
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
  const { context, calls } = page(
    [200, []], [200, { auto_save: false }], [201, { ...saved, password: 'synthetic' }], [200, entry], [204],
  );
  const account = context.pdfPasswords();
  account.$nextTick = () => {};
  account.$refs = {
    messages: { dataset: { never: 'Never', deleted: 'Deleted' } },
    label: { value: '  <b>Bank</b> ' }, password: { value: 'synthetic' },
  };
  await account.init();
  assert.equal(calls[0].url, '/api/pdf-passwords');
  assert.equal(calls[0].cache, 'no-store');
  assert.equal(calls[1].url, '/api/pdf-passwords/preferences');
  assert.equal(calls[1].cache, 'no-store');
  assert.equal(account.autoSave, false);
  const creating = account.add();
  assert.equal(account.$refs.password.value, '');
  await creating;
  assert.deepEqual(calls[2].body, { label: saved.label, password: 'synthetic' });
  assert.equal(JSON.stringify(account).includes('synthetic'), false);
  assert.equal(account.entries[0].label, saved.label);
  assert.equal(account.date(account.entries[0].last_used_at), 'Never');
  account.draft = entry.label;
  await account.rename(saved.id);
  assert.equal(calls[3].method, 'PATCH');
  assert.equal(calls[3].url, '/api/pdf-passwords/8');
  assert.deepEqual(calls[3].body, { label: entry.label });
  assert.equal(account.entries[0].label, entry.label);
  await account.change('DELETE', saved.id);
  assert.equal(calls[4].method, 'DELETE');
  assert.equal(calls[4].body, undefined);
  assert.equal(account.entries.length, 0);
  assert.equal(account.status, 'Deleted');
});

test('preferences change only on request, revert on encryption error, and retain saved entries', async () => {
  const { context, calls } = page(
    [200, [saved]], [200, { auto_save: false }], [409, { detail: 'Encryption unavailable' }],
    [200, { auto_save: true }], [200, { auto_save: false }],
  );
  const account = context.pdfPasswords();
  account.$refs = { messages: { dataset: { enabled: 'Enabled', disabled: 'Disabled' } } };
  await account.init();
  assert.equal(calls.length, 2);
  const input = { checked: true };
  await account.setAutoSave(input);
  assert.equal(input.checked, false);
  assert.equal(account.autoSave, false);
  assert.equal(account.error, 'Encryption unavailable');
  input.checked = true;
  await account.setAutoSave(input);
  assert.equal(account.status, 'Enabled');
  assert.equal(account.autoSave, true);
  input.checked = false;
  await account.setAutoSave(input);
  assert.equal(account.status, 'Disabled');
  assert.equal(account.autoSave, false);
  assert.equal(account.entries[0].id, saved.id);
  for (const [index, desired] of [true, true, false].entries()) {
    const request = calls[index + 2];
    assert.equal(request.url, '/api/pdf-passwords/preferences');
    assert.equal(request.method, 'PATCH');
    assert.deepEqual(request.body, { auto_save: desired });
  }
});

test('manual creation beyond 25 entries reaches the server', async () => {
  const { context, calls } = page([201, { ...saved, id: 26 }]);
  const account = context.pdfPasswords();
  account.$nextTick = () => {};
  account.$refs = { messages: { dataset: {} }, label: { value: 'New' }, password: { value: 'synthetic' } };
  account.entries = Array.from({ length: 25 }, (_, id) => ({ ...saved, id: id + 1 }));
  await account.add();
  assert.equal(calls[0].method, 'POST');
  assert.equal(account.entries.length, 26);
  assert.equal(account.$refs.password.value, '');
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

test('manual saving requires a successful unlock and clears the credential before a response', async () => {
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

test('auto-save can use an optional label or let the server choose, refreshing after success only', async () => {
  const { context, calls } = page(
    [200, []], [200, { auto_save: true }], [200, { unlocked: [], wrong_password: [3] }],
    [200, { unlocked: [3], wrong_password: [4] }], [200, [saved]], [200, { file_id: 4 }],
  );
  const choices = context.pdfUnlockChoices();
  await choices.init();
  assert.equal(choices.autoSave, true);
  const form = unlockForm('synthetic', '');
  await context.submitPdfPassword(form, [3], true);
  assert.equal(form.input.event, undefined);
  form.input.value = 'synthetic';
  await context.submitPdfPassword(form, [3, 4], true);
  assert.deepEqual(calls[3].body, { password: 'synthetic', file_ids: [3, 4] });
  assert.equal(form.input.event, 'pdf-password-saved');
  assert.equal(form.input.value, '');
  await choices.loadEntries();
  assert.equal(choices.entries.length, 1);
  const named = unlockForm('synthetic', ' Insurance ');
  await context.submitPdfPassword(named, [4], false);
  assert.deepEqual(calls[5].body, { password: 'synthetic', save_as: 'Insurance' });
  assert.equal(named.querySelector('[data-save-as]').value, '');
});

test('unavailable preferences do not disable saved choices or manual unlocking', async () => {
  const { context, calls } = page([200, [saved]], [503], [200, { file_id: 3 }], [200, { auto_save: 'false' }]);
  const choices = context.pdfUnlockChoices();
  await choices.init();
  assert.equal(choices.preferenceFailed, true);
  assert.equal(choices.autoSave, null);
  assert.equal(choices.entries[0].id, saved.id);
  await context.submitPdfPassword(unlockForm('synthetic'), [3], false);
  assert.deepEqual(calls[2].body, { password: 'synthetic' });
  await choices.loadPreference();
  assert.equal(choices.autoSave, null);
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
  const { context, calls } = page(
    [200, [saved]], [200, { auto_save: true }], [200, { file_id: 3 }], [200, { file_id: 3 }],
  );
  const choices = context.pdfUnlockChoices();
  await choices.init();
  assert.equal(choices.entries[0].label, saved.label);
  const form = unlockForm('unused', 'ignored', '8');
  await context.submitPdfPassword(form, [3], false);
  assert.deepEqual(calls[2].body, { password_id: 8 });
  assert.equal(form.input.event, undefined);
  const summary = context.fileSummary(3, 'failed');
  summary.$refs = { unlockForm: form };
  summary.watch = () => {};
  await summary.unlock(true);
  assert.equal(calls[3].url, '/api/files/3/unlock');
  assert.deepEqual(calls[3].body, { try_saved: true });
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

function lockedList(...responses) {
  const { context, calls } = page(...responses);
  const list = context.pdfLocked();
  list.$refs = { locked: { dataset: {
    progress: '{done}/{total}', result: '{unlocked} open, {wrong} wrong, {failed} left', unlocked: 'Open', wrong: 'None fits', error: 'Interrupted',
  } } };
  list.reloads = 0;
  list.loadEntries = async () => { list.reloads += 1; };
  return { list, calls };
}

const lockedFiles = count => Array.from({ length: count }, (_, index) => ({ id: index + 1, name: 'PDF ' + (index + 1), created_at: null }));

test('the retry covers every locked PDF in small groups and shows a result per PDF', async () => {
  const { list, calls } = lockedList(
    [200, lockedFiles(7)],
    [200, { unlocked: [1], wrong_password: [2, 3, 4], errors: [{ file_id: 5, error: 'Timed out' }] }],
    [200, { unlocked: [7], wrong_password: [6], errors: [] }],
    [200, { unlocked: [], wrong_password: [2, 3, 4, 5, 6], errors: [] }],
  );
  await list.init();
  assert.equal(calls[0].url, '/api/pdf-passwords/locked');
  await list.retryLocked();
  assert.equal(calls[1].url, '/api/files/unlock-batch');
  assert.deepEqual(calls[1].body, { try_saved: true, file_ids: [1, 2, 3, 4, 5] });
  assert.deepEqual(calls[2].body, { try_saved: true, file_ids: [6, 7] });
  assert.equal(list.lockedStatus, '2 open, 4 wrong, 1 left');
  assert.equal(list.locked[0].message, 'Open');
  assert.equal(list.locked[4].message, 'Timed out');
  assert.equal(list.reloads, 1);
  await list.retryLocked();
  assert.deepEqual(calls[3].body.file_ids, [2, 3, 4, 5, 6]);
  assert.equal(list.reloads, 1);
});

test('a rate limit stops the retry, keeps what was unlocked and names the reason', async () => {
  const { list, calls } = lockedList(
    [200, lockedFiles(12)],
    [429, { unlocked: [1], wrong_password: [], errors: [{ file_id: 2, error: 'Later' }], detail: 'Later' }],
  );
  await list.init();
  await list.retryLocked();
  assert.equal(calls.length, 2);
  assert.equal(list.lockedError, 'Later');
  assert.equal(list.waiting.length, 11);
  assert.equal(list.lockedStatus, '1 open, 0 wrong, 11 left');
  assert.equal(list.retrying, false);
  assert.equal(list.locked.some(file => file.state === 'checking'), false);
});

test('a failed list or a lost connection can be tried again', async () => {
  const { list } = lockedList([503], [200, lockedFiles(1)]);
  await list.init();
  assert.equal(list.lockedFailed, true);
  await list.loadLocked();
  assert.equal(list.lockedFailed, false);
  await list.retryLocked();
  assert.equal(list.lockedError, 'Interrupted');
  assert.equal(list.retrying, false);
});
