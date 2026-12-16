const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'list-return.js'), 'utf8');
const key = 'docuelevate.listReturn';

function openPage(url, storage) {
  const links = Array.from({ length: 2 }, () => ({
    href: '/files',
    dataset: { listReturn: 'Zurück zur Liste' },
    label: { textContent: 'Zurück zu den Dokumenten' },
    querySelector(selector) {
      assert.equal(selector, 'span');
      return this.label;
    },
  }));
  const events = {};
  vm.runInNewContext(source, {
    URL,
    location: new URL(url, 'https://docs.example'),
    sessionStorage: storage,
    window: { addEventListener(name, callback) { events[name] = callback; } },
    document: {
      querySelectorAll(selector) {
        assert.equal(selector, 'a[data-list-return]');
        return links;
      },
    },
  });
  return { links, events };
}

function tab() {
  const values = new Map();
  return { getItem: key => values.get(key), setItem: (key, value) => values.set(key, value) };
}

test('preserves search, filters, sorting and page across document views in the same tab', () => {
  const storage = tab();
  const list = '/files?search=Juni%20%26%20Juli&status=failed&sort_by=file_size&sort_order=asc&page=3';
  openPage(list + '#results', storage);
  assert.equal(storage.getItem(key), list);
  for (const page of ['/files/15', '/files/15/detail', '/files/15/process', '/files/15/annotations']) {
    const { links } = openPage(page, storage);
    for (const link of links) {
      assert.equal(link.href, list);
      assert.equal(link.label.textContent, 'Zurück zu den Dokumenten');
    }
  }
  assert.equal(openPage('/files/15', tab()).links[0].href, '/files');
});

test('restoring a work list from browser history restores its URL and translated label', () => {
  const storage = tab();
  const list = '/attention/failed?cause=password&page=3';
  const { events } = openPage(list, storage);
  assert.equal(storage.getItem(key), list);
  openPage('/files', storage);
  assert.equal(storage.getItem(key), '/files');
  events.pageshow({ persisted: true });
  for (const link of openPage('/files/15', storage).links) {
    assert.equal(link.href, list);
    assert.equal(link.label.textContent, 'Zurück zur Liste');
  }
});

test('rejects external URLs, unrelated paths, traversal and file pages', () => {
  for (const value of [
    '//evil.example', 'https://evil.example/files', 'https://docs.example/files', '/admin',
    '/files-other', '/files/15', '/attention/../admin', '/attention/%2e%2e/admin',
  ]) {
    const storage = tab();
    storage.setItem(key, value);
    const { links } = openPage('/files/15', storage);
    assert.equal(links[0].href, '/files', value);
    assert.equal(links[0].label.textContent, 'Zurück zu den Dokumenten');
  }
});

test('unavailable browser storage leaves the fallback link intact', () => {
  function blocked() { throw new Error('Storage disabled'); }
  const storage = { setItem: blocked, getItem: blocked };
  openPage('/files?status=failed', storage);
  assert.equal(openPage('/files/15', storage).links[0].href, '/files');
});
