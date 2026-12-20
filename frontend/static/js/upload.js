// frontend/static/js/upload.js
// Reusable drag-and-drop upload functionality for DocuElevate

// ── Configuration ─────────────────────────────────────────────────────────────
const MAX_FILE_SIZE = 500 * 1024 * 1024; // 500 MB

/** Fallback upload throttling values when window.uploadConfig is not set. */
const DEFAULT_UPLOAD_CONCURRENCY = 3;
const DEFAULT_UPLOAD_QUEUE_DELAY_MS = 500;

/** Maximum number of 429 retries before a file is permanently marked failed. */
const MAX_RATE_LIMIT_RETRIES = 5;

const DEFAULT_UPLOAD_I18N = {
  queuedBatch: 'Queued {count} file(s) for upload…',
  allComplete: 'All uploads completed ({done}/{total})',
  uploadingBatch: 'Uploading files ({done}/{total})',
  statusQueued: 'Queued',
  unsupportedType: 'Unsupported file type',
  tooLarge: 'Exceeds 500 MB limit',
  retryExhausted: 'Failed: rate limit retries exhausted',
  uploading: 'Uploading…',
  uploadingPercent: 'Uploading: {percent}%',
  duplicate: 'Duplicate – already processed (file #{fileId})',
  successTask: 'Success: Task ID: {taskId}',
  retryRateLimit: 'Rate limited – queued to retry…',
  errorHttp: 'Error: HTTP {status}',
  errorNetwork: 'Error: Network error',
  urlSuccess: 'Success! File "{filename}" ({size}) downloaded and queued for processing.',
  urlError: 'Error: {detail}',
  urlNetworkError: 'Network error: {detail}',
};

function uploadMessage(key, values = {}) {
  const configured = window.uploadI18n || {};
  let message = configured[key] || DEFAULT_UPLOAD_I18N[key] || key;
  Object.entries(values).forEach(([name, value]) => {
    message = message.replaceAll(`{${name}}`, String(value));
  });
  return message;
}

// ── Accepted MIME types (mirrors app/utils/allowed_types.py) ─────────────────
// All types processable by Gotenberg (LibreOffice, Chromium, or Markdown routes).
const ACCEPTED_TYPES = {
  // PDF
  'application/pdf': true,
  // Word
  'application/msword': true,
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': true,
  'application/vnd.openxmlformats-officedocument.wordprocessingml.template': true,
  'application/vnd.ms-word.document.macroEnabled.12': true,
  'application/vnd.ms-word.template.macroEnabled.12': true,
  // Excel
  'application/vnd.ms-excel': true,
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': true,
  'application/vnd.openxmlformats-officedocument.spreadsheetml.template': true,
  'application/vnd.ms-excel.sheet.macroEnabled.12': true,
  'application/vnd.ms-excel.sheet.binary.macroEnabled.12': true,
  // PowerPoint
  'application/vnd.ms-powerpoint': true,
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': true,
  'application/vnd.openxmlformats-officedocument.presentationml.template': true,
  'application/vnd.openxmlformats-officedocument.presentationml.slideshow': true,
  'application/vnd.ms-powerpoint.presentation.macroEnabled.12': true,
  // OpenDocument (LibreOffice native)
  'application/vnd.oasis.opendocument.text': true,
  'application/vnd.oasis.opendocument.spreadsheet': true,
  'application/vnd.oasis.opendocument.presentation': true,
  'application/vnd.oasis.opendocument.graphics': true,
  'application/vnd.oasis.opendocument.formula': true,
  // Images
  'image/jpeg': true, 'image/jpg': true, 'image/png': true,
  'image/gif': true, 'image/bmp': true, 'image/tiff': true,
  'image/webp': true, 'image/svg+xml': true,
  // Text / data
  'text/plain': true,
  'text/csv': true,
  'application/rtf': true,
  'text/rtf': true,
  // HTML (Gotenberg Chromium route)
  'text/html': true,
  // Markdown (Gotenberg Chromium/Markdown route)
  'text/markdown': true,
  'text/x-markdown': true,
};

// File extensions always accepted even when the browser reports no / wrong MIME type.
const ACCEPTED_EXTENSIONS = new Set([
  // PDF
  '.pdf',
  // Word
  '.doc', '.docx', '.docm', '.dot', '.dotx', '.dotm',
  // Excel
  '.xls', '.xlsx', '.xlsm', '.xlsb', '.xlt', '.xltx', '.xlw',
  // PowerPoint
  '.ppt', '.pptx', '.pptm', '.pps', '.ppsx', '.pot', '.potx',
  // OpenDocument
  '.odt', '.ods', '.odp', '.odg', '.odf',
  // Text / data
  '.rtf', '.txt', '.csv',
  // Images
  '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.tif', '.webp', '.svg',
  // Web
  '.html', '.htm',
  // Markdown
  '.md', '.markdown',
]);

// ── Adaptive throttle state ───────────────────────────────────────────────────
// Module-level so the backoff state persists across multiple drop/select events
// on the same page (rate limits are per-user on the server).
const _adaptiveState = {
  /** Current effective inter-slot delay (ms). null = use window.uploadConfig value. */
  delayMs: null,
  /** Current effective concurrency. null = use window.uploadConfig value. */
  concurrency: null,
  /** Consecutive successful uploads without a 429. Resets on each 429 or recovery step. */
  consecutiveOk: 0,
  /** Date.now() timestamp after which the queue may resume (set on 429 backoff). */
  pauseUntil: 0,
};

function _cfgDelay() {
  return (window.uploadConfig && window.uploadConfig.queueDelayMs != null)
    ? window.uploadConfig.queueDelayMs
    : DEFAULT_UPLOAD_QUEUE_DELAY_MS;
}

function _cfgConcurrency() {
  return (window.uploadConfig && window.uploadConfig.concurrency != null)
    ? window.uploadConfig.concurrency
    : DEFAULT_UPLOAD_CONCURRENCY;
}

/** Effective delay between upload slot starts (increased during backoff). */
function _effectiveDelay() {
  return _adaptiveState.delayMs !== null ? _adaptiveState.delayMs : _cfgDelay();
}

/** Fallback backoff multiplier when no Retry-After header is present. */
const FALLBACK_BACKOFF_MULTIPLIER = 4;
/** Minimum fallback pause duration (ms) when no Retry-After header is present. */
const MIN_FALLBACK_BACKOFF_MS = 5000;
/** Maximum inter-slot delay after repeated exponential backoff (ms). */
const MAX_BACKOFF_DELAY_MS = 30000;

/** Effective concurrency (reduced to 1 during backoff). */
function _effectiveConcurrency() {
  return _adaptiveState.concurrency !== null ? _adaptiveState.concurrency : _cfgConcurrency();
}

/**
 * Called when an HTTP 429 Too Many Requests response is received.
 * Pauses the queue and applies exponential backoff.
 * @param {number} retryAfterSeconds - Value of the Retry-After header (0 = absent).
 */
function _onRateLimited(retryAfterSeconds) {
  // Determine how long to pause – prefer the server's Retry-After; fall back to
  // FALLBACK_BACKOFF_MULTIPLIER × the current delay (minimum MIN_FALLBACK_BACKOFF_MS).
  const waitMs = retryAfterSeconds > 0
    ? retryAfterSeconds * 1000
    : Math.max(_effectiveDelay() * FALLBACK_BACKOFF_MULTIPLIER, MIN_FALLBACK_BACKOFF_MS);

  _adaptiveState.pauseUntil = Date.now() + waitMs;
  // Exponential backoff on the inter-slot delay, capped at MAX_BACKOFF_DELAY_MS.
  _adaptiveState.delayMs = Math.min(_effectiveDelay() * 2, MAX_BACKOFF_DELAY_MS);
  // Serialize uploads while we recover.
  _adaptiveState.concurrency = 1;
  _adaptiveState.consecutiveOk = 0;

  console.warn(
    `[DocuElevate] Rate limited. Pausing ${waitMs} ms. ` +
    `New delay: ${_adaptiveState.delayMs} ms, concurrency: 1.`
  );
}

/**
 * Called after each successful (non-429) upload.
 * After 5 consecutive successes, gently recovers toward the configured values.
 */
function _onUploadSuccess() {
  _adaptiveState.consecutiveOk++;
  if (_adaptiveState.consecutiveOk < 5) return;

  // One recovery step every 5 successes.
  _adaptiveState.consecutiveOk = 0;
  const cfgDelay = _cfgDelay();
  const cfgConc = _cfgConcurrency();

  if (_adaptiveState.delayMs !== null && _adaptiveState.delayMs > cfgDelay) {
    _adaptiveState.delayMs = Math.max(Math.round(_adaptiveState.delayMs * 0.75), cfgDelay);
    if (_adaptiveState.delayMs <= cfgDelay) _adaptiveState.delayMs = null; // fully recovered
  }
  if (_adaptiveState.concurrency !== null && _adaptiveState.concurrency < cfgConc) {
    _adaptiveState.concurrency = Math.min(_adaptiveState.concurrency + 1, cfgConc);
    if (_adaptiveState.concurrency >= cfgConc) _adaptiveState.concurrency = null; // fully recovered
  }
}

// ── Directory traversal helpers ───────────────────────────────────────────────

/**
 * Read all entries from a DirectoryReader, handling the browser's 100-entry
 * per-batch limit by calling readEntries() repeatedly.
 * @param {FileSystemDirectoryReader} reader
 * @returns {Promise<FileSystemEntry[]>}
 */
function readAllDirectoryEntries(reader) {
  return new Promise((resolve, reject) => {
    const entries = [];
    function readBatch() {
      reader.readEntries((batch) => {
        if (batch.length === 0) { resolve(entries); return; }
        entries.push(...batch);
        readBatch();
      }, reject);
    }
    readBatch();
  });
}

/**
 * Recursively collect all File objects from a FileSystemEntry tree.
 * @param {FileSystemEntry} entry
 * @param {File[]} files - accumulator
 * @returns {Promise<void>}
 */
async function traverseFileEntry(entry, files) {
  if (entry.isFile) {
    await new Promise((resolve) => {
      entry.file((file) => { files.push(file); resolve(); }, resolve);
    });
  } else if (entry.isDirectory) {
    const subEntries = await readAllDirectoryEntries(entry.createReader());
    for (const sub of subEntries) {
      await traverseFileEntry(sub, files);
    }
  }
}

/**
 * Extract all File objects from a DataTransfer, recursively expanding any
 * dropped directories.  Falls back gracefully to dataTransfer.files when the
 * FileSystem Entry API is unavailable (Safari < 11.1, some mobile browsers).
 *
 * IMPORTANT: DataTransferItemList is only accessible synchronously during the
 * drop event handler.  All entries and fallback File objects must be collected
 * in a single synchronous pass before any `await`, otherwise the browser clears
 * the list after the first yield — causing only the first file to be captured
 * when multiple files are dropped.
 *
 * @param {DataTransfer} dataTransfer
 * @returns {Promise<File[]>}
 */
async function getFilesFromDataTransfer(dataTransfer) {
  if (dataTransfer.items && dataTransfer.items.length > 0) {
    // ── Synchronous pass ───────────────────────────────────────────────────
    // Collect all FileSystemEntry objects and any plain File fallbacks NOW,
    // before the first `await`, while the DataTransferItemList is still valid.
    const entries = [];
    const fallbackFiles = [];
    for (let i = 0; i < dataTransfer.items.length; i++) {
      const item = dataTransfer.items[i];
      const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
      if (entry) {
        entries.push(entry);
      } else if (item.kind === 'file') {
        const file = item.getAsFile();
        if (file) fallbackFiles.push(file);
      }
    }
    // ── Asynchronous traversal ─────────────────────────────────────────────
    // DataTransferItemList is no longer needed here; we work only with the
    // already-captured FileSystemEntry objects and File objects.
    const files = [...fallbackFiles];
    for (const entry of entries) {
      await traverseFileEntry(entry, files);
    }
    return files;
  }
  return Array.from(dataTransfer.files || []);
}

// ── Core queue runner ─────────────────────────────────────────────────────────

/**
 * Validate and queue files for upload with adaptive throttling.
 *
 * Files are pre-rendered as progress rows so the user immediately sees the
 * full list.  The queue runner respects the current effective concurrency and
 * delay, slowing down automatically when the server signals rate limiting (429).
 *
 * @param {File[]|FileList} files
 * @param {HTMLElement} progressContainer
 * @param {HTMLElement} statusMessage
 */
function processFiles(files, progressContainer, statusMessage) {
  const fileArray = Array.from(files);
  if (!fileArray.length) return;

  if (statusMessage) {
    statusMessage.textContent = uploadMessage('queuedBatch', { count: fileArray.length });
  }

  // Per-batch counters tracked in closure variables (avoids fragile DOM queries).
  const total = fileArray.length;
  let done = 0;
  let conversionWarningShown = false;

  function updateStatus() {
    if (!statusMessage) return;
    if (done === total) {
      statusMessage.textContent = uploadMessage('allComplete', { done, total });
      window.dispatchEvent(new CustomEvent('allUploadsComplete', { detail: { total, completed: done } }));
    } else {
      statusMessage.textContent = uploadMessage('uploadingBatch', { done, total });
    }
  }

  function markDone() {
    done++;
    updateStatus();
  }

  // Pre-create one progress row per file.
  const queueItems = fileArray.map((file) => {
    const row = document.createElement('div');
    row.className = 'flex flex-col mb-2';
    const safeFileName = window.escapeHtml(file.name);
    row.innerHTML = `
      <div class="flex justify-between">
        <span class="text-sm truncate" title="${safeFileName}">${safeFileName}</span>
        <span class="text-xs text-gray-500">${formatFileSize(file.size)}</span>
      </div>
      <div class="w-full bg-gray-200 h-2 rounded-full mt-1">
        <div class="file-progress-bar bg-gray-300 h-2 rounded-full" style="width:0%"></div>
      </div>
      <div class="file-status text-xs text-gray-400 mt-1">${window.escapeHtml(uploadMessage('statusQueued'))}</div>
    `;
    if (progressContainer) progressContainer.appendChild(row);
    return {
      file,
      progressBar: row.querySelector('.file-progress-bar'),
      statusEl: row.querySelector('.file-status'),
      retryCount: 0,
    };
  });

  // Mutable queue – rate-limited items are pushed back to the front.
  const queue = [...queueItems];
  let active = 0;

  function scheduleNext() {
    // Respect global backoff pause.
    const pauseRemaining = _adaptiveState.pauseUntil - Date.now();
    if (pauseRemaining > 0) {
      setTimeout(scheduleNext, pauseRemaining + 50);
      return;
    }

    while (active < _effectiveConcurrency() && queue.length > 0) {
      const item = queue.shift();
      active++;

      // Validate before hitting the network.
      const typeError = _uploadTypeError(item.file);
      if (typeError) {
        item.progressBar.className = 'file-progress-bar bg-red-500 h-2 rounded-full';
        item.statusEl.textContent = typeError;
        item.statusEl.className = 'text-xs text-red-500 mt-1';
        // The legacy adapter has no visible rows if the global queue fails to load.
        if (!progressContainer && !conversionWarningShown && typeError === window.uploadConfig?.conversionRequired) {
          window.alert(typeError);
          conversionWarningShown = true;
        }
        active--;
        markDone();
        // No HTTP request – skip straight to next without adding delay.
        scheduleNext();
        continue;
      }

      if (item.file.size > MAX_FILE_SIZE) {
        item.progressBar.className = 'file-progress-bar bg-red-500 h-2 rounded-full';
        item.statusEl.textContent = uploadMessage('tooLarge');
        item.statusEl.className = 'text-xs text-red-500 mt-1';
        active--;
        markDone();
        scheduleNext();
        continue;
      }

      _uploadSingleFile(item.file, item.progressBar, item.statusEl, markDone)
        .then((result) => {
          active--;
          if (result.rateLimited) {
            _onRateLimited(result.retryAfterSeconds);
            item.retryCount++;
            if (item.retryCount < MAX_RATE_LIMIT_RETRIES) {
              // Re-insert at the front of the queue to retry after the pause.
              queue.unshift(item);
            } else {
              item.progressBar.className = 'file-progress-bar bg-red-500 h-2 rounded-full';
              item.statusEl.textContent = uploadMessage('retryExhausted');
              item.statusEl.className = 'text-xs text-red-500 mt-1';
              markDone();
            }
            // Resume after the backoff window.
            const wait = Math.max(_adaptiveState.pauseUntil - Date.now() + 50, 0);
            setTimeout(scheduleNext, wait);
          } else {
            // Success or permanent error – wait the configured delay before next slot.
            setTimeout(scheduleNext, _effectiveDelay());
          }
        });
    }
  }

  scheduleNext();
}

/**
 * Return the localized reason an upload is unavailable, or null for an accepted file.
 * @param {File} file
 * @returns {string|null}
 */
function _uploadTypeError(file) {
  const config = window.uploadConfig || {};
  const ext = '.' + file.name.split('.').pop().toLowerCase();
  const mime = (file.type || '').split(';', 1)[0].trim().toLowerCase();
  if (config.conversionExtensions?.includes(ext) || config.conversionMimeTypes?.includes(mime)) {
    return config.conversionRequired;
  }
  return ACCEPTED_TYPES[file.type] || ACCEPTED_EXTENSIONS.has(ext) ? null : uploadMessage('unsupportedType');
}

/**
 * Upload a single file via XHR, returning a structured result.
 * Detects HTTP 429 responses and reads the Retry-After / X-RateLimit-Reset
 * headers so the caller can apply precise backoff.
 *
 * @param {File} file
 * @param {HTMLElement} progressBar
 * @param {HTMLElement} statusEl
 * @param {Function} onTerminal - Called when the file reaches a terminal state (success or permanent error).
 * @returns {Promise<{rateLimited: boolean, retryAfterSeconds: number}>}
 */
function _uploadSingleFile(file, progressBar, statusEl, onTerminal) {
  statusEl.textContent = uploadMessage('uploading');
  statusEl.className = 'text-xs text-gray-600 mt-1';
  progressBar.style.width = '0%';
  progressBar.className = 'file-progress-bar bg-blue-500 h-2 rounded-full';

  return new Promise((resolve) => {
    const formData = new FormData();
    formData.append('file', file);

    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/ui-upload', true);

    const csrfToken = typeof getCsrfToken === 'function' ? getCsrfToken() : '';
    if (csrfToken) xhr.setRequestHeader('X-CSRF-Token', csrfToken);

    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        const pct = Math.round((e.loaded / e.total) * 100);
        progressBar.style.width = pct + '%';
        statusEl.textContent = uploadMessage('uploadingPercent', { percent: pct });
      }
    };

    xhr.onload = () => {
      if (xhr.status === 200) {
        const result = JSON.parse(xhr.responseText);
        progressBar.style.width = '100%';

        if (result.status === 'duplicate' && result.duplicate_of) {
          // Exact duplicate – no processing task was created
          progressBar.className = 'file-progress-bar bg-yellow-400 h-2 rounded-full';
          statusEl.textContent = uploadMessage('duplicate', { fileId: result.duplicate_of.original_file_id });
          statusEl.className = 'text-xs text-yellow-600 mt-1';
          if (typeof window.onDocuElevateUploadQueued === 'function') {
            window.onDocuElevateUploadQueued({
              duplicateFileId: result.duplicate_of.original_file_id,
              filename: file.name
            });
          }
        } else {
          const taskId = result.task_id || (Array.isArray(result.task_ids) ? result.task_ids[0] : null);
          progressBar.className = 'file-progress-bar bg-green-500 h-2 rounded-full';
          statusEl.textContent = uploadMessage('successTask', { taskId: taskId || '' });
          statusEl.className = 'text-xs text-green-600 mt-1';
          if (typeof window.onDocuElevateUploadQueued === 'function') {
            window.onDocuElevateUploadQueued({
              operationId: result.operation_id,
              taskId,
              taskIds: result.task_ids || (taskId ? [taskId] : []),
              filename: file.name
            });
          }
        }
        _onUploadSuccess();
        onTerminal();
        resolve({ rateLimited: false, retryAfterSeconds: 0 });

      } else if (xhr.status === 429) {
        // Parse Retry-After (seconds integer).
        let retryAfter = parseInt(xhr.getResponseHeader('Retry-After') || '0', 10);
        if (!retryAfter) {
          // Fall back to X-RateLimit-Reset (Unix timestamp).
          const reset = parseInt(xhr.getResponseHeader('X-RateLimit-Reset') || '0', 10);
          if (reset) retryAfter = Math.max(reset - Math.floor(Date.now() / 1000), 1);
        }
        progressBar.className = 'file-progress-bar bg-yellow-400 h-2 rounded-full';
        statusEl.textContent = uploadMessage('retryRateLimit');
        statusEl.className = 'text-xs text-yellow-600 mt-1';
        resolve({ rateLimited: true, retryAfterSeconds: retryAfter });

      } else {
        progressBar.className = 'file-progress-bar bg-red-500 h-2 rounded-full';
        statusEl.textContent = uploadMessage('errorHttp', { status: xhr.status });
        statusEl.className = 'text-xs text-red-500 mt-1';
        onTerminal();
        resolve({ rateLimited: false, retryAfterSeconds: 0 });
      }
    };

    xhr.onerror = () => {
      progressBar.className = 'file-progress-bar bg-red-500 h-2 rounded-full';
      statusEl.textContent = uploadMessage('errorNetwork');
      statusEl.className = 'text-xs text-red-500 mt-1';
      onTerminal();
      resolve({ rateLimited: false, retryAfterSeconds: 0 });
    };

    xhr.send(formData);
  });
}

// ── Legacy single-file entry point (kept for backward compat) ─────────────────

/**
 * Validate and upload a single file (legacy path – wraps the queue runner).
 * @param {File} file
 * @param {HTMLElement} progressContainer
 * @param {HTMLElement} statusMessage
 */
function validateAndUpload(file, progressContainer, statusMessage) {
  processFiles([file], progressContainer, statusMessage);
}

/**
 * Format a byte count for human-readable display.
 * @param {number} bytes
 * @returns {string}
 */
function formatFileSize(bytes) {
  if (bytes === 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

// ── Drag-and-drop initialiser ─────────────────────────────────────────────────

/**
 * Wire up drag-and-drop on an element with full directory-traversal support.
 * @param {HTMLElement} element
 * @param {HTMLElement} progressContainer
 * @param {HTMLElement} statusMessage
 * @param {Object} [options]
 * @param {string} [options.dragOverClass] - CSS class added during drag-over
 */
function initDragAndDrop(element, progressContainer, statusMessage, options = {}) {
  if (!element) {
    console.error('[DocuElevate] Element not found for drag-and-drop initialization');
    return;
  }

  element.addEventListener('dragover', (e) => {
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = 'copy';
    if (options.dragOverClass) element.classList.add(options.dragOverClass);
  });

  element.addEventListener('dragleave', (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (options.dragOverClass) element.classList.remove(options.dragOverClass);
  });

  element.addEventListener('drop', async (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (options.dragOverClass) element.classList.remove(options.dragOverClass);

    const files = await getFilesFromDataTransfer(e.dataTransfer);
    if (files.length > 0) processFiles(files, progressContainer, statusMessage);
  });
}
