const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'attention-delivery.js'), 'utf8');
const destination = 'upload_to_user_integration_7';

function openGroup(fetch) {
  const window = { location: { reload() { window.refreshed = true; } } };
  const page = vm.createContext({ window, fetch, URLSearchParams });
  vm.runInContext(source, page);
  const group = page.deliveryGroup(destination, [1, 2], { busy: false });
  group.$root = { dataset: { confirm: 'Skip {count}?' } };
  return { group, window, checked: () => vm.runInContext('deliveryOptionQueue', page) };
}

test('group actions require a supported option for every remaining document', async () => {
  const calls = [];
  const { group, checked } = openGroup(async url => {
    calls.push(url);
    const modes = url.includes('/1/') ? ['as_is', 'split', 'link'] : ['as_is', 'link'];
    return { ok: true, json: async () => ({ modes }) };
  });
  group.check(1);
  await checked();
  assert.equal(group.supports('split', 1), true);
  assert.equal(group.supports('link'), false);
  group.check();
  await checked();
  assert.equal(group.supports('split'), false);
  assert.equal(group.supports('link'), true);
  await group.submit('split');
  assert.deepEqual(calls, [1, 2].map(id => '/api/files/' + id + '/delivery-options?destination=' + destination));
});

test('one rejected override keeps its row actionable without resending the accepted one', async () => {
  const sent = [];
  const { group, window } = openGroup(async (url, options) => {
    sent.push([url, JSON.parse(options.body)]);
    const file_id = url.includes('/1/') ? 1 : 2;
    return {
      ok: sent.length !== 2,
      json: async () => ({ file_id, subtask_name: destination, task_id: 'accepted' }),
    };
  });
  group.options = { 1: ['shrink'], 2: ['shrink'] };
  await group.submit('shrink');
  assert.equal(window.refreshed, undefined);
  assert.equal(group.finished[1], 'queued');
  assert.deepEqual([...group.failed], [2]);
  await group.submit('shrink');
  assert.deepEqual(sent, [1, 2, 2].map(id => ['/api/files/' + id + '/redeliver', { destination, mode: 'shrink' }]));
  assert.equal(window.refreshed, true);
});

test('bulk retry checks the destination and skip requires confirmation for just the outstanding rows', async () => {
  const sent = [];
  const { group, window } = openGroup(async (url, options) => {
    sent.push([url, JSON.parse(options.body)]);
    const queued = [
      { file_id: 1, destination, task_id: 'accepted' },
      { file_id: 2, destination: 'upload_to_s3', task_id: 'unrelated' },
    ];
    return { ok: true, json: async () => ({ queued, skipped_ids: [2] }) };
  });
  await group.submit('retry');
  assert.deepEqual([...group.failed], [2]);
  window.confirm = () => false;
  await group.submit('skip');
  assert.equal(sent.length, 1);
  window.confirm = text => text === 'Skip 1?';
  await group.submit('skip');
  assert.deepEqual(sent, [
    ['/api/files/bulk-redeliver', { destination, file_ids: [1, 2] }],
    ['/api/files/skip-delivery', { destination, file_ids: [2] }],
  ]);
  assert.equal(group.finished[2], 'skipped');
  assert.equal(window.refreshed, true);
});
