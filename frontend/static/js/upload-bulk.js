/* HTTP carries bytes; the websocket only advertises capacity and status.
 * IndexedDB stores metadata, never a second copy of the selected corpus. */
(function () {
  // Without HTTPS (a NAS opened by its IP address) browsers offer neither Service Workers nor
  // crypto.randomUUID, which the resumable queue needs. upload.js then uploads directly.
  if (window.isSecureContext === false) return;
  const useDedicatedController = typeof Worker !== 'undefined' && !window.uploadQueueTestMode;
  // The adapter is included by the base layout. Keep an accidental second tag
  // from starting a second controller (and a competing upload worker).
  if (useDedicatedController && window.__docuElevateUploadQueueStarted) return;
  if (useDedicatedController) window.__docuElevateUploadQueueStarted = true;
  /** Text of the queue in the page's language; base.html passes the `upload_queue.*` translations. */
  function t(key, values = {}) {
    const text = window.uploadConfig?.messages?.[key] || key;
    return text.replace(/\{(\w+)\}/g, (match, name) => (name in values ? String(values[name]) : match));
  }
  const addedMessage = count => (count ? t(count === 1 ? 'added_one' : 'added_other', { count }) : t('skipped_unsupported'));
  const MIME_ALIASES = { 'image/jpg': 'image/jpeg', 'text/rtf': 'application/rtf' };
  function uploadTypePrecheck(file, tryAnyway = false) {
    const config = window.uploadConfig || {};
    const name = String(file?.name || '');
    const extension = name.includes('.') ? `.${name.split('.').pop().toLowerCase()}` : '';
    const mime = String(file?.type || '').split(';', 1)[0].trim().toLowerCase();
    const normalizedMime = MIME_ALIASES[mime] || mime;
    // Content inspection can fix a misleading file type, but cannot enable conversion.
    if (config.conversionExtensions?.includes(extension) || config.conversionMimeTypes?.includes(normalizedMime)) {
      return { ok: false, blocked: true, reason: config.conversionRequired };
    }
    if (tryAnyway) return { ok: true };
    const extensions = new Set((config.allowedExtensions || []).map(value => String(value).toLowerCase()));
    const mimes = new Set((config.allowedMimeTypes || []).map(value => String(value).toLowerCase()));
    if (!extensions.size || !mimes.size) return { ok: true };
    const generic = !normalizedMime || normalizedMime === 'application/octet-stream';
    if (!extension || !extensions.has(extension)) return { ok: false, reason: extension ? t('ext_unsupported') : t('ext_missing') };
    if (!generic && normalizedMime && !mimes.has(normalizedMime)) return { ok: false, reason: t('mime_unsupported') };
    return { ok: true };
  }
  let skippedCandidates = [], selectionGeneration = 0;
  function acceptedFiles(files, tryAnyway, maxSize) {
    return Array.from(files || []).filter(file => {
      if (!file) return false;
      const check = file.size > maxSize
        ? { ok: false, blocked: true, reason: t('too_large') }
        : uploadTypePrecheck(file, tryAnyway);
      if (!check.ok) skippedCandidates.push({ id: crypto.randomUUID(), file, ...check });
      return check.ok;
    });
  }
  function globalPopup() {
    const panel = document.getElementById('globalUploadQueue');
    if (!panel) return null;
    const reopen = document.getElementById('globalUploadQueueReopen');
    const diagnosticsPanel = document.getElementById('globalUploadQueueDiagnosticsPanel');
    const diagnosticsButton = document.getElementById('globalUploadQueueDiagnosticsButton');
    const addFilesButton = document.getElementById('globalUploadQueueAddFiles');
    const addFilesInput = document.getElementById('globalUploadQueueFileInput');
    const archiveButton = document.getElementById('globalUploadQueueArchiveCompleted');
    const retryButton = document.getElementById('globalUploadQueueRetryFailed');
    const discardButton = document.getElementById('globalUploadQueueDiscardUnsent');
    const clearButton = document.getElementById('globalUploadQueueClear');
    const actionFeedback = document.getElementById('globalUploadQueueActionFeedback');
    const clearSkippedButton = document.getElementById('globalUploadQueueClearSkipped');
    const actionButtons = [archiveButton, retryButton, discardButton, clearButton, clearSkippedButton].filter(Boolean);
    let minimized = false;
    const show = () => { minimized = false; panel.classList.remove('hidden'); reopen?.classList.add('hidden'); };
    const hide = () => { minimized = true; panel.classList.add('hidden'); reopen?.classList.remove('hidden'); };
    document.getElementById('globalUploadQueueMinimize')?.addEventListener('click', hide);
    document.getElementById('globalUploadQueueClose')?.addEventListener('click', hide);
    reopen?.addEventListener('click', show);
    addFilesButton?.addEventListener('click', () => { show(); addFilesInput?.click(); });
    let actionHandler = null;
    const runAction = (action, keys) => { if (actionBusy) return; if (!actionHandler) { if (actionFeedback) actionFeedback.textContent = t('actions_unavailable'); return; } actionBusy = true; actionButtons.forEach(button => { button.disabled = true; }); if (actionFeedback) actionFeedback.textContent = t('action_running'); actionHandler?.(action, keys); };
    archiveButton?.addEventListener('click', () => runAction('archiveCompleted'));
    retryButton?.addEventListener('click', () => runAction('retryFailed'));
    discardButton?.addEventListener('click', () => runAction('discardUnsent'));
    clearButton?.addEventListener('click', () => { if (typeof window.confirm === 'function' && !window.confirm(t('clear_confirm'))) return; skippedCandidates = []; selectionGeneration += 1; renderSkipped(); runAction('clearQueue'); });
    clearSkippedButton?.addEventListener('click', () => { skippedCandidates = []; renderSkipped(); });
    let actionBusy = false;
    function renderSkipped() {
      const section = document.getElementById('globalUploadQueueSkipped');
      const rows = document.getElementById('globalUploadQueueSkippedRows');
      if (!section || !rows) return;
      section.classList.toggle('hidden', !skippedCandidates.length);
      const title = document.getElementById('globalUploadQueueSkippedTitle');
      if (title) title.textContent = t('skipped_count', { count: skippedCandidates.length });
      rows.replaceChildren();
      for (const candidate of skippedCandidates.slice(0, 100)) {
        const row = document.createElement('div'); row.className = 'flex items-center justify-between gap-2 rounded border border-amber-200 px-2 py-1';
        row.append(`${candidate.file.name} — ${candidate.reason}`);
        const actions = document.createElement('span'); actions.className = 'shrink-0 flex gap-1';
        if (!candidate.blocked) {
          const retry = document.createElement('button');
          retry.type = 'button';
          retry.className = 'rounded border border-amber-400 px-2 py-1 text-[11px] text-amber-800';
          retry.textContent = t('try_anyway');
          retry.addEventListener('click', () => {
            if (!skippedCandidates.includes(candidate)) return;
            skippedCandidates = skippedCandidates.filter(item => item.id !== candidate.id);
            renderSkipped();
            void window.processFiles?.([candidate.file], { tryAnyway: true });
          });
          actions.append(retry);
        }
        const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700'; remove.textContent = t('remove'); remove.addEventListener('click', () => { skippedCandidates = skippedCandidates.filter(item => item.id !== candidate.id); renderSkipped(); });
        actions.append(remove); row.append(actions); rows.append(row);
      }
      if (skippedCandidates.length > 100) { const more = document.createElement('div'); more.className = 'pt-1 text-center text-gray-500'; more.textContent = t('more_skipped', { count: skippedCandidates.length - 100 }); rows.append(more); }
    }
    addFilesInput?.addEventListener('change', event => { const files = event.target?.files; if (files?.length) void window.processFiles?.(files); event.target.value = ''; });
    const states = { queued: t('state_queued'), uploading: t('state_uploading'), accepted: t('state_accepted'), duplicate: t('state_duplicate'), processing: t('state_processing'), complete: t('state_complete'), completed: t('state_complete'), needs_files: t('state_needs_files'), failed: t('state_failed'), transfer_failed: t('state_transfer_failed') };
    const errors = { transfer_rejected: t('error_transfer_rejected'), network_retrying: t('error_network_retrying'), file_inspection_failed: t('error_inspection'), server_status_missing: t('error_status_missing') };
    const healthLabel = health => ({ healthy: t('health_healthy'), stalled: t('health_stalled'), unknown: t('unknown') }[String(health || '').toLowerCase()] || String(health || t('unknown')));
    const renderDiagnostics = details => {
      const list = document.getElementById('globalUploadQueueDiagnostics');
      if (!list) return;
      const entries = [
        [t('d_service_worker'), details.serviceWorker || t('checking')],
        [t('d_controller'), details.controller || t('not_active_yet')],
        [t('d_worker'), details.worker || t('starting')],
        [t('d_phase'), details.phase || t('not_started')],
        [t('d_paused'), details.pausedReason || t('no')],
        [t('d_capacity'), details.capacity || t('not_known_yet')],
        [t('d_websocket'), details.websocket || t('not_connected_yet')],
        [t('d_persisted'), details.persisted || t('checking')],
        [t('d_storage'), details.storage || t('checking')],
        [t('d_queue'), details.queue || t('zero_files')],
      ];
      list.replaceChildren();
      for (const [label, value] of entries) { const term = document.createElement('dt'); term.className = 'font-medium'; term.textContent = label; const description = document.createElement('dd'); description.textContent = value; list.append(term, description); }
    };
    let diagnosticsHandler = null;
    diagnosticsButton?.addEventListener('click', () => { show(); diagnosticsPanel?.classList.remove('hidden'); diagnosticsButton.setAttribute('aria-expanded', 'true'); void diagnosticsHandler?.(); });
    return { panel, show, beginSelection() { show(); const summary = document.getElementById('globalUploadQueueSummary'); const notice = document.getElementById('globalUploadQueueNotice'); if (summary) summary.textContent = t('reading_files'); if (notice) notice.textContent = t('preparing_selection'); }, renderDiagnostics, setDiagnosticsHandler(handler) { diagnosticsHandler = handler; }, render(payload, options = {}) {
      const summary = document.getElementById('globalUploadQueueSummary');
      const notice = document.getElementById('globalUploadQueueNotice');
      const rows = document.getElementById('globalUploadQueueRows');
      const queue = payload.queue || []; const total = Number(payload.total ?? queue.length);
      const counts = payload.counts || {};
      const accepted = Number(payload.accepted ?? counts.accepted ?? queue.filter(item => item.fileId != null).length);
      const failed = Number(payload.failed ?? counts.failed ?? queue.filter(item => String(item.state || '').includes('failed')).length);
      const complete = Number(payload.complete ?? counts.complete ?? queue.filter(item => ['complete', 'completed'].includes(item.state)).length);
      const needsFiles = Number(payload.needsFiles ?? counts.needsFiles ?? queue.filter(item => item.state === 'needs_files').length);
      const processing = Number(payload.processing ?? counts.processing ?? queue.filter(item => item.state === 'processing').length);
      if (summary) {
        const groups = [
          [needsFiles, t('group_needs_files')], [Number(counts.ready || 0), t('group_ready')],
          [Number(counts.uploading || 0), t('group_uploading')],
          [Number(counts.waiting ?? Math.max(0, accepted - complete - processing - Number(counts.duplicate || 0))), t('group_waiting')],
          [processing, t('state_processing')], [complete, t('state_complete')],
          [Number(counts.duplicate || 0), t('group_duplicates')], [failed, t('state_failed')]
        ];
        summary.textContent = t('total', { count: total }) + (total ? `\n${groups.filter(([count]) => count > 0).map(([count, label]) => `${count} ${label}`).join(' · ')}` : t('list_empty'));
      }
      if (notice) notice.textContent = [payload.message, payload.snapshotError ? t('snapshot_error', { error: payload.snapshotError }) : '', payload.processingHealth?.status ? t('backlog', { status: healthLabel(payload.processingHealth.status) }) : ''].filter(Boolean).join(' ');
      const acceptedTotal = Math.max(0, accepted);
      const processed = complete + Number(counts.duplicate ?? 0);
      const processingBase = Math.max(acceptedTotal, processed);
      const transferProgress = document.getElementById('globalUploadQueueTransferProgress');
      const processingProgress = document.getElementById('globalUploadQueueProcessingProgress');
      const transferLabel = document.getElementById('globalUploadQueueTransferLabel');
      const processingLabel = document.getElementById('globalUploadQueueProcessingLabel');
      if (transferProgress) transferProgress.style.width = `${total ? Math.min(100, (acceptedTotal / total) * 100) : 0}%`;
      if (processingProgress) processingProgress.style.width = `${processingBase ? Math.min(100, (processed / processingBase) * 100) : 0}%`;
      if (transferProgress) { transferProgress.setAttribute('aria-valuemax', '100'); transferProgress.setAttribute('aria-valuenow', String(total ? Math.min(100, acceptedTotal / total * 100) : 0)); transferProgress.setAttribute('aria-valuetext', t('count_of', { count: acceptedTotal, total })); }
      if (processingProgress) { processingProgress.setAttribute('aria-valuemax', '100'); processingProgress.setAttribute('aria-valuenow', String(processingBase ? Math.min(100, processed / processingBase * 100) : 0)); processingProgress.setAttribute('aria-valuetext', t('count_of', { count: processed, total: processingBase })); }
      if (transferLabel) transferLabel.textContent = t('count_of', { count: acceptedTotal, total });
      if (processingLabel) processingLabel.textContent = t('count_of', { count: processed, total: processingBase });
      if (actionFeedback && payload.actionFeedback?.message) actionFeedback.textContent = payload.actionFeedback.message;
      if (payload.actionFeedback && typeof payload.actionFeedback.busy === 'boolean') { actionBusy = payload.actionFeedback.busy; actionButtons.forEach(button => { button.disabled = actionBusy; }); }
      if (rows) {
        rows.replaceChildren();
        const rank = item => String(item.state).includes('failed') ? 0 : ['queued', 'needs_files', 'processing'].includes(item.state) ? 1 : 2;
        const shown = [...queue].sort((a, b) => rank(a) - rank(b)).slice(0, 100);
        for (const item of shown) {
          const row = document.createElement('div');
          row.className = 'flex items-center justify-between gap-2 rounded border px-2 py-1';
          const reason = item.errorCode === 'unsupported_type' || /\(415\)/.test(item.error || '')
            ? `: ${t('error_unsupported_type')}`
            : item.error ? `: ${item.error}` : item.errorCode ? `: ${errors[item.errorCode] || t('error_transfer')}` : '';
          row.textContent = `${item.name || t('file')} — ${states[item.state] || t('state_unknown')}${reason}`;
          if (item.key) {
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'shrink-0 rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700';
            remove.textContent = t('remove');
            remove.setAttribute('aria-label', t('remove_item', { name: item.name || t('file') }));
            remove.disabled = actionBusy;
            remove.addEventListener('click', () => runAction('removeItems', [item.key]));
            row.appendChild(remove);
          }
          rows.appendChild(row);
        }
        if (total > shown.length) {
          const more = document.createElement('div');
          more.className = 'pt-1 text-center text-gray-500';
          more.textContent = t('rows_shown', { count: shown.length, total });
          rows.appendChild(more);
        }
      }
      renderSkipped();
      if (total || skippedCandidates.length || payload.unavailable) diagnosticsButton?.classList.remove('hidden');
      else diagnosticsButton?.classList.add('hidden');
      if (payload.diagnostics) renderDiagnostics(payload.diagnostics);
      if (options.open && (!minimized || options.force)) show();
    }, setActionHandler(handler) { actionHandler = handler; }};
  }
  const popup = globalPopup();
  if (useDedicatedController) {
    const worker = new Worker('/static/js/upload-controller-worker.js?v=upload-i18n-1');
    let registration;
    let latestRevision = -1;
    let latestStatus = { total: 0, accepted: 0, complete: 0, failed: 0, needsFiles: 0, processing: 0 };
    const diagnostic = { serviceWorker: t('starting'), controller: t('not_active_yet'), worker: t('starting'), phase: t('phase_init'), pausedReason: '', capacity: t('not_known_yet'), websocket: t('not_connected_yet'), persisted: t('checking'), storage: t('checking'), queue: t('zero_files') };
    const owner = crypto.randomUUID();
    const csrf = () => typeof getCsrfToken === 'function' ? getCsrfToken() : '';
    function postSW(message) {
      return new Promise((resolve, reject) => {
        const controller = registration?.active?.postMessage ? registration.active : navigator.serviceWorker?.controller;
        if (!controller) return reject(new Error('Persistent upload queue is unavailable'));
        const channel = new MessageChannel();
        const timer = setTimeout(() => { channel.port1.close(); reject(new Error(t('sw_no_answer'))); }, ['clearAll', 'archiveMany'].includes(message.op) ? 60000 : 10000);
        channel.port1.onmessage = event => { clearTimeout(timer); channel.port1.close(); event.data?.ok ? resolve(event.data.result) : reject(new Error(event.data?.error || 'Queue error')); };
        controller.postMessage({ ...message, principal: window.uploadConfig?.queueOwner || 'single-user' }, [channel.port2]);
      });
    }
    function diagnosticsFrom(payload = {}) {
      const report = payload.diagnostics || {};
      diagnostic.worker = report.worker || diagnostic.worker;
      diagnostic.phase = report.phase || diagnostic.phase;
      diagnostic.pausedReason = report.pausedReason || '';
      diagnostic.capacity = report.capacity ? t('capacity_detail', { slots: report.capacity.slots ?? '?', bytes: formatBytes(report.capacity.maxBytes), source: report.capacity.source || 'Server', at: report.capacity.at || t('time_unknown') }) : diagnostic.capacity;
      diagnostic.websocket = report.websocket ? `${report.websocket.state || t('unknown')} (${report.websocket.at || t('time_unknown')})` : diagnostic.websocket;
      diagnostic.queue = t('queue_detail', { total: payload.total ?? latestStatus.total, accepted: payload.accepted ?? latestStatus.accepted, complete: payload.complete ?? latestStatus.complete, failed: payload.failed ?? latestStatus.failed });
      return diagnostic;
    }
    function formatBytes(value) { return Number.isFinite(Number(value)) ? `${(Number(value) / 1024 / 1024).toFixed(1)} MB` : t('unlimited'); }
    async function refreshDiagnostics() {
      diagnostic.serviceWorker = registration ? t('registered', { state: registration.active?.state || registration.installing?.state || t('state_waiting') }) : t('not_registered');
      diagnostic.controller = navigator.serviceWorker?.controller ? t('active') : t('active_after_reload');
      try { diagnostic.persisted = navigator.storage?.persisted ? (await navigator.storage.persisted() ? t('persist_confirmed') : t('persist_unconfirmed')) : t('query_unsupported'); } catch (_) { diagnostic.persisted = t('query_failed'); }
      try { const estimate = await navigator.storage?.estimate?.(); diagnostic.storage = estimate ? t('count_of', { count: formatBytes(estimate.usage), total: formatBytes(estimate.quota) }) : t('query_unsupported'); } catch (_) { diagnostic.storage = t('query_failed'); }
      popup?.renderDiagnostics(diagnostic);
    }
    popup?.setDiagnosticsHandler(refreshDiagnostics);
    function render(payload) {
      if (Number.isFinite(payload.revision)) {
        if (payload.revision <= latestRevision) return;
        latestRevision = payload.revision;
      }
      latestStatus = { ...latestStatus, ...payload };
      const pending = Number(payload.total || 0) > Number(payload.complete || 0);
      const newDrop = payload.added === true;
      const opensForWork = pending && (payload.restored === true || newDrop);
      diagnosticsFrom(payload);
      popup?.render({ ...payload, diagnostics: diagnostic }, { open: opensForWork, force: newDrop });
      const container = document.getElementById('uploadProgress');
      const status = document.getElementById('statusMessage');
      if (status) status.textContent = payload.message || '';
      if (!container || !payload.queue) return;
      container.replaceChildren();
      const states = { queued: t('state_waiting'), uploading: t('state_uploading'), accepted: t('state_accepted'), duplicate: t('state_duplicate'), processing: t('state_processing'), complete: t('state_complete'), completed: t('state_complete'), needs_files: t('state_needs_files'), failed: t('state_failed'), transfer_failed: t('state_transfer_failed') };
      for (const item of payload.queue.slice(0, 100)) { const row = document.createElement('div'); row.className = 'text-xs mb-1'; row.textContent = `${item.name} — ${states[item.state] || t('state_unknown')}`; container.appendChild(row); }
      const accepted = payload.accepted ?? payload.queue.filter(item => item.fileId).length;
      if (status) status.textContent = t('accepted_summary', { count: accepted, total: payload.total ?? payload.queue.length, message: payload.message || '' });
    }
    worker.onmessage = event => {
      const message = event.data || {};
      if (message.type === 'sw') postSW({ op: message.op, ...(message.batchId ? { batchId: message.batchId } : {}), ...(message.items ? { items: message.items } : {}), ...(message.generation != null ? { generation: message.generation } : {}), ...(message.keys ? { keys: message.keys } : {}), ...(message.states ? { states: message.states } : {}), ...(message.kind ? { kind: message.kind } : {}), ...(message.requireNoFileId ? { requireNoFileId: true } : {}), ...(message.key ? { key: message.key } : {}), ...(message.owner ? { owner: message.owner } : {}), ...(message.ttl ? { ttl: message.ttl } : {}) }).then(result => worker.postMessage({ type: 'swResponse', id: message.id, ok: true, result })).catch(error => worker.postMessage({ type: 'swResponse', id: message.id, ok: false, error: String(error) }));
      if (message.type === 'status') render(message);
      if (message.type === 'ready') { diagnostic.worker = t('worker_ready'); diagnosticsFrom(message); }
      if (message.type === 'accepted') window.onDocuElevateUploadQueued?.(message);
    };
    navigator.serviceWorker?.addEventListener?.('message', event => {
      const message = event.data;
      if (message?.type === 'uploadQueueChanged' && message.principal === (window.uploadConfig?.queueOwner || 'single-user')) {
        worker.postMessage({ ...message, type: 'queueChanged' });
      }
    });
    popup?.setActionHandler(async (action, keys) => {
      try {
        await ensureStarted();
        worker.postMessage({ type: 'action', action, ...(keys?.length ? { keys } : {}) });
      } catch (error) {
        popup?.render({ ...latestStatus, actionFeedback: { busy: false, message: t('action_not_run', { error: error.message || error }) } });
      }
    });
    async function waitForActivation(candidate) {
      if (!candidate || candidate.state === 'activated') return;
      await new Promise((resolve, reject) => {
        const finish = error => { clearTimeout(timer); candidate.removeEventListener('statechange', changed); error ? reject(error) : resolve(); };
        const changed = () => {
          if (candidate.state === 'activated') finish();
          if (candidate.state === 'redundant') finish(new Error(t('sw_update_failed')));
        };
        const timer = setTimeout(() => finish(new Error(t('sw_update_slow'))), 15000);
        candidate.addEventListener('statechange', changed);
        changed();
      });
    }
    async function start() {
      if (!navigator.serviceWorker) throw new Error('This browser needs Service Worker support for resumable uploads');
      registration = await navigator.serviceWorker.register('/upload-queue-sw.js?v=queue-actions-3', { scope: '/', updateViaCache: 'none' });
      await waitForActivation(registration.installing || registration.waiting || registration.active);
      await navigator.serviceWorker.ready;
      const handshake = await postSW({ op: 'clearState' });
      if (handshake?.protocol !== 2) throw new Error(t('sw_outdated'));
      if (navigator.storage?.persist) await navigator.storage.persist().catch(() => false);
      await refreshDiagnostics();
      worker.postMessage({ type: 'init', principal: window.uploadConfig?.queueOwner || 'single-user', owner, csrf: csrf(), config: window.uploadConfig || {} });
    }
    let startPromise;
    function ensureStarted() {
      if (!startPromise) startPromise = start().catch(error => { diagnostic.phase = t('unavailable'); diagnostic.pausedReason = t('sw_start_failed'); render({ ...latestStatus, unavailable: true, message: String(error), actionFeedback: { busy: false, message: t('queue_unavailable', { error: error.message || error }) } }); throw error; });
      return startPromise;
    }
    window.beginUploadSelection = () => popup?.beginSelection();
    window.processFiles = async (files, options = {}) => {
      const generation = selectionGeneration;
      const added = acceptedFiles(files, options.tryAnyway, window.uploadConfig?.maxFileSize || 1024 * 1024 * 1024);
      popup?.render({ ...latestStatus, skipped: skippedCandidates.length, message: addedMessage(added.length), diagnostics: diagnostic }, { open: true });
      if (!added.length) return;
      const total = Number(latestStatus.total || 0) + added.length;
      popup?.render({ ...latestStatus, total, message: addedMessage(added.length), diagnostics: diagnostic }, { open: true });
      await ensureStarted(); if (generation !== selectionGeneration) return;
      worker.postMessage({ type: 'add', files: added, tryAnyway: Boolean(options.tryAnyway), generation });
    };
    window.addEventListener('DOMContentLoaded', () => { void ensureStarted().catch(() => {}); });
    return;
  }
  const WINDOW = 200, HASH_WORKERS = 2, MAX_RETRIES = 5;
  const principal = window.uploadConfig?.queueOwner || 'single-user';
  const owner = crypto.randomUUID(); // Each tab has its own lease identity.
  const storageKey = `docuelevate.upload.batch.${principal}`;
  let registration;
  let preflightWorker;
  const preflightJobs = new Map();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const csrf = () => {
    const token = typeof getCsrfToken === 'function' ? getCsrfToken() : '';
    return token ? { 'X-CSRF-Token': token } : {};
  };
  function postSW(message) {
    return new Promise((resolve, reject) => {
      const controller = navigator.serviceWorker?.controller || registration?.active;
      if (!controller) return reject(new Error('Persistent upload queue is unavailable'));
      const channel = new MessageChannel();
      const timer = setTimeout(() => { channel.port1.close(); reject(new Error('Queue acknowledgement timed out')); }, 10000);
      channel.port1.onmessage = event => {
        clearTimeout(timer); channel.port1.close();
        event.data?.ok ? resolve(event.data.result) : reject(new Error(event.data?.error || 'Queue error'));
      };
      controller.postMessage({ ...message, principal }, [channel.port2]);
    });
  }
  async function ensureSW() {
    if (!navigator.serviceWorker) throw new Error('This browser needs Service Worker support for resumable uploads');
    registration = await navigator.serviceWorker.register('/upload-queue-sw.js', { scope: '/' });
    await navigator.serviceWorker.ready;
    if (navigator.storage?.persist) await navigator.storage.persist().catch(() => false);
  }
  async function json(url, options = {}) {
    for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
      let response;
      try { response = await fetch(url, { ...options, headers: { ...csrf(), ...options.headers } }); }
      catch (error) { if (attempt === MAX_RETRIES - 1) throw error; await sleep(500 * 2 ** attempt); continue; }
      if ((response.status === 429 || response.status >= 500) && attempt < MAX_RETRIES - 1) {
        const value = response.headers.get('Retry-After');
        const seconds = Number(value);
        const delay = value && !Number.isFinite(seconds) ? Date.parse(value) - Date.now() : seconds * 1000;
        await sleep(Math.max(500 * 2 ** attempt, delay || 0)); continue;
      }
      if (!response.ok) throw new Error(`Upload request failed (${response.status})`);
      return response.json();
    }
  }
  function windows(items) { const result = []; for (let i = 0; i < items.length; i += WINDOW) result.push(items.slice(i, i + WINDOW)); return result; }
  function slots(capacity) { return Math.max(0, Math.min(Number(capacity?.slots ?? 0), Number(window.uploadConfig?.concurrency ?? 3))); }
  function selectReady(queue, capacity) {
    const selected = []; let bytes = 0;
    const maxBytes = capacity?.max_bytes == null ? Infinity : Number(capacity.max_bytes);
    for (const item of queue) {
      if (selected.length >= slots(capacity)) break;
      if (item.state !== 'queued' || item.fileId || !item.file || !item.sha256 || item.duplicateOf) continue;
      if (bytes + item.file.size > maxBytes) continue;
      selected.push(item); bytes += item.file.size;
    }
    return selected;
  }
  function matchReselected(savedItems, files) {
    const bySignature = new Map();
    for (const file of files) {
      const signature = JSON.stringify([file.name, file.size, file.lastModified || 0]);
      if (!bySignature.has(signature)) bySignature.set(signature, []);
      bySignature.get(signature).push(file);
    }
    return savedItems.map(item => {
      const signature = JSON.stringify([item.name, item.size, item.lastModified || 0]);
      const file = bySignature.get(signature)?.shift();
      return { ...item, file, state: item.fileId ? item.state : (file ? 'queued' : 'needs_files') };
    });
  }
  function deduplicate(items) {
    if (window.uploadConfig?.enableDeduplication === false) {
      items.forEach(item => { delete item.duplicateOf; });
      return items;
    }
    const seen = new Map();
    for (const item of items) {
      delete item.duplicateOf;
      if (!item.sha256 || item.state === 'failed') continue;
      const candidates = seen.get(item.sha256);
      if (candidates) candidates.push(item); else seen.set(item.sha256, [item]);
    }
    for (const candidates of seen.values()) {
      // Prefer an admitted item, then a currently transferable item. A
      // needs_files entry must never suppress a reselected copy.
      const leader = candidates.find(candidate => candidate.fileId) || candidates.find(candidate => candidate.file);
      if (!leader) continue;
      for (const candidate of candidates) {
        if (candidate.key === leader.key) continue;
        candidate.duplicateOf = leader.key;
        if (leader.fileId) { candidate.state = 'duplicate'; candidate.fileId = leader.fileId; }
      }
    }
    return items;
  }
  function applyPreflightResults(group, result) {
    const byClient = new Map(group.map(item => [item.key, item]));
    for (const entry of result.files || []) {
      const item = byClient.get(entry.client_id);
      if (item && entry.state === 'duplicate') { item.state = 'duplicate'; item.fileId = entry.file_id; }
    }
  }
  function digest(item) {
    return new Promise((resolve, reject) => {
      if (!preflightWorker) {
        preflightWorker = new Worker('/static/js/upload-preflight-worker.js');
        preflightWorker.onmessage = event => {
          const job = preflightJobs.get(event.data?.id);
          if (!job) return;
          preflightJobs.delete(event.data.id);
          event.data.error ? job.reject(new Error(event.data.error)) : job.resolve(event.data);
        };
        preflightWorker.onerror = error => {
          const failure = new Error(error?.message || 'File inspection failed');
          for (const job of preflightJobs.values()) job.reject(failure);
          preflightJobs.clear(); preflightWorker.terminate(); preflightWorker = null;
        };
      }
      preflightJobs.set(item.key, { resolve, reject });
      preflightWorker.postMessage({ id: item.key, file: item.file, name: item.file.name, mime: item.file.type });
    });
  }
  function shutdownPreflightWorker() {
    if (!preflightWorker) return;
    preflightWorker.terminate(); preflightWorker = null;
    const failure = new Error('Upload page closed');
    for (const job of preflightJobs.values()) job.reject(failure);
    preflightJobs.clear();
  }
  window.addEventListener('pagehide', shutdownPreflightWorker);
  function metadata(item, batchId) {
    return { key: item.key, batchId: item.batchId || batchId, name: item.name, size: item.size, lastModified: item.lastModified,
      state: item.state, sha256: item.sha256, mime: item.mime, fileId: item.fileId, duplicateOf: item.duplicateOf, tryAnyway: Boolean(item.tryAnyway) };
  }
  class Queue {
    constructor(container, status) {
      this.container = container; this.status = status; this.queue = []; this.batchId = null; this.batchIds = [];
      this.capacity = { slots: 0, max_bytes: 0 }; this.running = false;
      this.pendingAdds = [];
      this.refreshPromise = null;
    }
    message(text) { if (this.status) this.status.textContent = text; }
    render() {
      popup?.render({ queue: this.queue, total: this.queue.length, accepted: this.queue.filter(item => item.fileId != null).length }, { open: false });
      if (!this.container) return;
      this.container.replaceChildren();
      for (const item of this.queue.slice(0, 100)) {
        const row = document.createElement('div'); row.className = 'text-xs mb-1';
        const states = { queued: t('state_waiting'), accepted: t('state_accepted'), duplicate: t('state_duplicate_short'), processing: t('state_processing'),
          complete: t('state_complete'), completed: t('state_complete'), failed: t('state_failed'), needs_files: t('state_needs_files_short') };
        row.textContent = `${item.name} — ${states[item.state] || item.state}`; this.container.appendChild(row);
      }
      const accepted = this.queue.filter(item => item.fileId).length;
      this.message(t('accepted_background', { count: accepted, total: this.queue.length }));
    }
    async persist(items) { if (items.length) await postSW({ op: 'putMany', items: items.map(item => metadata(item, this.batchId)) }); }
    async restore() {
      try {
        await ensureSW();
        const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
        const pointers = JSON.parse(localStorage.getItem(`${storageKey}.batches`) || '[]');
        let discovered = [];
        try { discovered = await postSW({ op: 'listBatches' }); } catch (_) { /* local pointers remain a compatibility fallback */ }
        this.batchIds = [...new Set([...(discovered || []), ...(pointers || []), saved?.batchId].filter(Boolean))];
        if (!this.batchIds.length) return;
        this.batchId = this.batchIds[0];
        const snapshots = await Promise.all(this.batchIds.map(batchId => postSW({ op: 'snapshot', batchId })));
        this.queue = snapshots.flat().map(item => ({ ...item, state: item.fileId ? item.state : 'needs_files' }));
        await this.refresh(); this.render(); this.connectEvents();
        if (this.queue.some(item => !item.fileId)) this.message(t('restored_reselect'));
      } catch (error) { this.message(String(error)); }
    }
    async refresh() {
      if (!this.batchId) return;
      if (this.refreshPromise) return this.refreshPromise;
      this.refreshPromise = (async () => {
      let cursor = null;
      do {
        const snapshot = await json(`/api/uploads/batches/${encodeURIComponent(this.batchId)}?limit=${WINDOW}${cursor === null ? "" : `&cursor=${cursor}`}`);
        await this.reconcile(snapshot.items || []);
        cursor = snapshot.next_cursor ?? null;
      } while (cursor !== null);
      this.capacity = await json(`/api/uploads/capacity?batch_id=${encodeURIComponent(this.batchId)}`);
      })();
      try { return await this.refreshPromise; } finally { this.refreshPromise = null; }
    }
    async reconcile(items) {
      const byClient = new Map(this.queue.map(item => [item.key, item])); const changed = [];
      for (const server of items) {
        const item = byClient.get(server.client_id);
        if (item && server.file_id) { item.fileId = server.file_id; item.state = server.state; changed.push(item); }
      }
      await this.persist(changed); this.render();
    }
    connectEvents() {
      if (!this.batchId || typeof WebSocket === 'undefined') return;
      this.socket?.close(); clearTimeout(this.wsTimer); clearInterval(this.heartbeat);
      const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/uploads/events?batch_id=${encodeURIComponent(this.batchId)}`);
      this.socket = socket;
      socket.onopen = () => { void this.refresh().catch(error => this.message(String(error))); this.heartbeat = setInterval(() => { if (socket.readyState === WebSocket.OPEN) socket.send("capacity"); }, 5000); };
      socket.onmessage = event => {
        try {
          const message = JSON.parse(event.data);
          if (message.capacity) this.capacity = message.capacity;
          if (message.type === 'capacity' && message.slots !== undefined) this.capacity = message;
          const items = message.snapshot?.items || message.items;
          if (items) void this.reconcile(items).catch(error => this.message(String(error)));
          if (message.snapshot?.truncated || message.truncated) void this.refresh().catch(error => this.message(String(error)));
        } catch (_) { /* REST reconciliation also runs after reconnect. */ }
      };
      socket.onclose = () => { if (this.socket === socket) clearInterval(this.heartbeat); if (this.socket === socket) this.wsTimer = setTimeout(() => this.connectEvents(), 5000); };
    }
    async enqueue(files, options = {}) {
      const maxSize = window.uploadConfig?.maxFileSize || MAX_FILE_SIZE;
      const list = Array.from(files || []).filter(file =>
        file && file.size <= maxSize && uploadTypePrecheck(file, options.tryAnyway).ok
      );
      if (!list.length) return;
      if (this.running) {
        // Keep the drop zone live. The active scheduler finishes its current
        // batch, then starts this addition as a separate server batch.
        this.pendingAdds.push({ files: list, tryAnyway: Boolean(options.tryAnyway) });
        this.message(t('more_noted', { count: this.pendingAdds.reduce((count, batch) => count + batch.files.length, 0) }));
        return;
      }
      this.running = true;
      try {
        await ensureSW();
        if (!options.append && this.batchId && this.queue.some(item => !item.fileId)) {
          await this.refresh(); this.queue = matchReselected(this.queue, list);
          for (const item of this.queue) if (list.includes(item.file) && !item.fileId) item.tryAnyway = Boolean(options.tryAnyway);
          if (!this.queue.some(item => item.file && !item.fileId)) {
            this.message(t('selection_mismatch')); return;
          }
        } else {
          this.socket?.close(); this.batchId = null;
          const additions = list.map(file => ({ key: crypto.randomUUID(), file, name: file.name, size: file.size, lastModified: file.lastModified || 0, state: 'queued', tryAnyway: Boolean(options.tryAnyway) }));
          this.queue = [...this.queue, ...additions];
          const clientBatchId = crypto.randomUUID();
          const batch = await json('/api/uploads/batches', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ client_batch_id: clientBatchId, total_files: list.length, total_bytes: list.reduce((sum, file) => sum + file.size, 0) }) });
          this.batchId = batch.batch_id; additions.forEach(item => { item.batchId = this.batchId; }); this.batchIds = [...new Set([...this.batchIds, this.batchId])];
          localStorage.setItem(storageKey, JSON.stringify({ batchId: this.batchId }));
          const pointerKey = `${storageKey}.batches`;
          const remember = () => { const current = JSON.parse(localStorage.getItem(pointerKey) || '[]'); if (!current.includes(this.batchId)) current.push(this.batchId); localStorage.setItem(pointerKey, JSON.stringify(current)); };
          if (navigator.locks?.request) await navigator.locks.request(`docuelevate-upload-pointers-${principal}`, remember); else remember();
        }
        if (this.queue.length && this.queue.every(item => item.fileId || item.state === 'duplicate') && !this.queue.some(item => item.state === 'failed')) {
          window.dispatchEvent?.(new CustomEvent('allUploadsComplete', { detail: { total: this.queue.length, completed: this.queue.length } }));
        }
        await this.persist(this.queue); this.connectEvents(); this.render();
        // Hash and send in bounded windows, so the first files can start while
        // the rest of a large selection has not yet been inspected.
        const pendingBatchIds = [...new Set(this.queue.filter(item => item.file && !item.fileId).map(item => item.batchId || this.batchId))];
        for (const pendingBatchId of pendingBatchIds) {
          this.batchId = pendingBatchId;
          for (const group of windows(this.queue.filter(item => item.file && !item.fileId && (item.batchId || this.batchId) === pendingBatchId))) {
          for (let i = 0; i < group.length; i += HASH_WORKERS) {
            await Promise.all(group.slice(i, i + HASH_WORKERS).map(async item => {
              try { const result = await digest(item); item.sha256 = result.sha256; item.mime = result.mime; }
              catch (error) { item.state = 'failed'; this.message(String(error)); }
            }));
          }
          deduplicate(this.queue);
          const check = group.filter(item => item.state === 'queued' && !item.duplicateOf);
          if (check.length) applyPreflightResults(check, await json('/api/uploads/preflight', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ batch_id: this.batchId, files: check.map(item => ({ client_id: item.key, sha256: item.sha256, size: item.size })) }) }));
          deduplicate(this.queue); await this.persist(group);
          this.capacity = await json(`/api/uploads/capacity?batch_id=${encodeURIComponent(this.batchId)}`);
          await this.run(group); this.render();
          }
        }
      } catch (error) { this.message(t('paused_saved', { error: error.message })); }
      finally {
        this.running = false;
        const next = this.pendingAdds.shift();
        if (next?.files.length) void this.enqueue(next.files, { append: true, tryAnyway: next.tryAnyway });
      }
    }
    async send(item) {
      if (!await postSW({ op: 'lease', key: item.key, owner, ttl: 60000 })) return false;
      const renewal = setInterval(() => postSW({ op: 'lease', key: item.key, owner, ttl: 60000 }).catch(() => {}), 10000);
      try {
        const body = new FormData(); body.append('file', item.file); body.append('batch_id', item.batchId || this.batchId);
        body.append('client_id', item.key); body.append('sha256', item.sha256); if (item.tryAnyway) body.append('inspect_content', 'true');
        const result = await json('/api/uploads/files', { method: 'POST', body });
        item.fileId = result.file_id; item.state = result.duplicate ? 'duplicate' : result.state || 'accepted';
        await this.persist([item]);
        window.onDocuElevateUploadQueued?.({ fileId: item.fileId, filename: item.name, state: item.state });
        return true;
      } catch (error) { item.state = 'failed'; await this.persist([item]); this.message(String(error)); return false; }
      finally { clearInterval(renewal); await postSW({ op: 'release', key: item.key, owner }).catch(() => {}); }
    }
    async run(group) {
      while (group.some(item => item.state === 'queued' && !item.fileId && !item.duplicateOf)) {
        const selected = selectReady(group, this.capacity);
        if (!selected.length) {
          this.message(t('waiting_capacity')); await sleep(2000);
          this.capacity = await json(`/api/uploads/capacity?batch_id=${encodeURIComponent(this.batchId)}`); continue;
        }
        const results = await Promise.all(selected.map(item => this.send(item)));
        deduplicate(this.queue); await this.persist(group); this.render();
        if (results.every(result => !result)) { await sleep(2000); await this.refresh(); }
        this.capacity = await json(`/api/uploads/capacity?batch_id=${encodeURIComponent(this.batchId)}`);
      }
    }
  }
  window.PersistentBulkUploadQueue = Queue;
  window.processFiles = async (files, container, status, options = {}) => {
    if (container && typeof container === 'object' && Object.prototype.hasOwnProperty.call(container, 'tryAnyway')) { options = container; container = undefined; status = undefined; }
    const added = acceptedFiles(files, options.tryAnyway, window.uploadConfig?.maxFileSize || MAX_FILE_SIZE);
    popup?.render({ total: (window.docuElevateUploadQueue?.queue?.length || 0) + added.length, message: addedMessage(added.length) }, { open: true });
    if (!added.length) return;
    popup?.show();
    let queue = window.docuElevateUploadQueue;
    if (!queue) { queue = new Queue(container, status); window.docuElevateUploadQueue = queue; await queue.restore(); }
    if (container) queue.container = container;
    if (status) queue.status = status;
    if (queue.ready) await queue.ready;
    return queue.enqueue(added, options);
  };
  window.addEventListener('DOMContentLoaded', () => {
    const queue = new Queue(document.getElementById('uploadProgress'), document.getElementById('statusMessage'));
    window.docuElevateUploadQueue = queue;
    queue.ready = queue.restore();
  });
  window.uploadQueueTestHelpers = { windows, slots, applyPreflightResults, matchReselected, deduplicate, selectReady, digest };
})();
