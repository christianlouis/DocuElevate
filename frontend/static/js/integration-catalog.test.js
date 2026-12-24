const test = require('node:test');
const assert = require('node:assert/strict');
const { filterCatalog, freeName, placeOf } = require('./integration-catalog.js');

const services = [
  { label: 'Dropbox', text: 'Legt Dokumente ab.', keywords: '', group: 'cloud' },
  { label: 'Überwachter Ordner', text: 'Holt neue Dateien.', keywords: 'scanner dropbox', group: 'intake' },
];
const found = (query, group) => filterCatalog(services, query, group).map((service) => service.label);

test('search looks at name, sentence and keywords, with every word and without accents', () => {
  assert.deepEqual(found('DROPBOX', ''), ['Dropbox', 'Überwachter Ordner']);
  assert.deepEqual(found('uberwacht scanner', ''), ['Überwachter Ordner']);
  assert.deepEqual(found('dropbox xyz', ''), []);
  assert.deepEqual(found(' ', 'cloud'), ['Dropbox']);
});

test('a second set-up gets a free name', () => {
  assert.equal(freeName('WebDAV', []), 'WebDAV');
  assert.equal(freeName('WebDAV', ['WebDAV', 'WebDAV 2']), 'WebDAV 3');
});

test('the place names server and folder but never the rest of an address', () => {
  const place = (config) => placeOf({ config }, { DROPBOX: 'Dropbox' });
  assert.equal(place({ url: 'https://u:pw@cloud.example.com/dav/key', folder: '/Post' }), 'cloud.example.com · /Post');
  assert.equal(place({ url: 'https://hooks.example.com/secret?token=1' }), 'hooks.example.com');
  assert.equal(place({ source_type: 'dropbox', folder_path: '/Scans' }), 'Dropbox · /Scans');
  assert.equal(place({ source_type: 'local', folder_path: '/scans' }), '/scans');
  assert.equal(place({ url: 'nonsense' }), '');
  assert.equal(placeOf({ config: null }, {}), '');
});
