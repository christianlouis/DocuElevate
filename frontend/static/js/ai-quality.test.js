const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function pages() {
  const requests = [];
  const context = vm.createContext({
    async fetch(url, options) {
      assert.equal(options.method, 'POST');
      const body = options.body && JSON.parse(options.body);
      requests.push({ url, body });
      return {
        ok: true,
        json: async () => ({
          processed_files: body?.file_ids?.map(file_id => ({ file_id })),
          at_top: body?.step_up ? [2] : [],
        }),
      };
    },
  });
  for (const script of ['file-summary.js', 'attention-review.js', 'attention.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, script), 'utf8'), context);
  }
  const file = context.fileSummary(1, 'failed');
  file.watch = () => {}; // Polling for the finished task is independent of level selection.
  const review = context.reviewList([42]);
  const group = context.attentionGroup([1, 2, 3, 4], { 1: 'next', 2: 'top', 3: 'own' });
  group.$refs = { list: { dataset: { error: 'failed' } } };
  group.remove = () => {};
  return { requests, file, review, group };
}

test('only a click queues the chosen level and a pending review stays open', async () => {
  const { requests, file, review, group } = pages();
  assert.equal(requests.length, 0);
  await file.queue('reprocess', 'standard');
  await review.reprocess(1, 'gruendlich');
  await review.reprocess(1, 'maximal');
  await group.retry(2, 'maximal');
  await group.retry(3);
  assert.deepEqual(requests, [
    { url: '/api/files/1/reprocess', body: { quality_level: 'standard' } },
    { url: '/api/files/1/reprocess', body: { quality_level: 'gruendlich' } },
    { url: '/api/files/2/reprocess', body: { quality_level: 'maximal' } },
    { url: '/api/files/3/reprocess', body: undefined },
  ]);
  assert.ok(review.running.includes(1));
});

test('bulk step-up includes top-level documents and skips disabled AI and own keys', async () => {
  const { requests, group } = pages();
  await group.retryAll(true);
  assert.deepEqual(requests, [
    { url: '/api/files/bulk-reprocess', body: { file_ids: [1, 2], step_up: true } },
  ]);
  assert.equal(group.atTop, 1);
  assert.equal(group.canStepUp, false);
  await group.retryAll(true);
  assert.equal(requests.length, 1);
  await group.retryAll(false);
  assert.deepEqual(requests[1].body, { file_ids: [3], step_up: false });
  assert.deepEqual(group.ids, [4]);
});
