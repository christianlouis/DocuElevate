const test = require('node:test');
const assert = require('node:assert/strict');
const { sumLanes } = require('./queue-page.js');

test('adds up priority lanes, drops empty queues and puts the longest first', () => {
  const queues = { default: 0, celery: null, uploads: 2, document_processor: 1, 'document_processor\x06\x169': 4 };
  assert.deepEqual(sumLanes(queues), [['document_processor', 5], ['uploads', 2]]);
});

test('copes with a missing answer', () => {
  assert.deepEqual(sumLanes(undefined), []);
});
