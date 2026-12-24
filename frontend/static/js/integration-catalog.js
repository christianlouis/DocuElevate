/* Search and selection of the services on the Integrations page, and the line that tells two set-ups apart. */
(function (root) {
  'use strict';

  function plain(text) {
    return String(text || '').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');
  }

  /** Services of a group whose name, sentence or keywords contain every word of the search. */
  function filterCatalog(services, query, group) {
    const words = plain(query).split(/\s+/).filter(Boolean);
    return services.filter((service) => {
      if (group && service.group !== group) return false;
      const text = plain(`${service.label} ${service.text} ${service.keywords}`);
      return words.every((word) => text.includes(word));
    });
  }

  /** "Dropbox", and "Dropbox 2" when that name is taken. */
  function freeName(label, taken) {
    const names = new Set(taken);
    let name = label;
    for (let number = 2; names.has(name); number += 1) name = `${label} ${number}`;
    return name;
  }

  function hostOf(url) {
    // Only the server: the rest of an address may hold a key.
    try { return new URL(url).host; } catch (error) { return ''; }
  }

  /** Where a connected service points to, for example "cloud.example.com · /Post". */
  function placeOf(integration, labels) {
    const config = integration.config || {};
    const source = config.source_type && config.source_type !== 'local'
      ? labels[String(config.source_type).toUpperCase()] || '' : '';
    const account = config.url ? hostOf(config.url) : config.recipient || config.host || config.bucket
      || (config.container ? `${config.account_name}/${config.container}` : '');
    const folder = config.folder || config.folder_path || config.folder_prefix || config.prefix || '';
    return [source, account, folder].filter((part) => typeof part === 'string' && part).join(' · ');
  }

  const api = { filterCatalog, freeName, placeOf };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.integrationCatalog = api;
})(typeof window !== 'undefined' ? window : globalThis);
