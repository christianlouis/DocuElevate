// New post (#1754): hands files to the classic upload queue and says in plain words how far they are.
(function () {
  'use strict';

  const texts = JSON.parse(document.getElementById('add-data').textContent);
  const table = document.getElementById('table');
  const busy = document.getElementById('globalUploadQueue');
  const plainRows = document.getElementById('plain-rows');
  const toStack = document.getElementById('to-stack');
  const toHome = document.getElementById('to-home');
  const skipped = document.getElementById('globalUploadQueueSkipped');
  const summary = document.getElementById('globalUploadQueueSummary');
  const uploaded = new Set();
  // Without HTTPS the browser has no resumable queue. upload.js then sends the files directly, into its own rows.
  const direct = window.isSecureContext === false;

  // upload.js and upload-bulk.js expect these two from common.js, which belongs to the classic interface.
  window.getCsrfToken = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  window.escapeHtml = (value) => {
    const node = document.createElement('i');
    node.textContent = value ?? '';
    return node.innerHTML.replaceAll('"', '&quot;').replaceAll("'", '&#039;');
  };

  function add(files) {
    if (!files.length) return;
    if (direct) {
      busy.classList.remove('hidden');
      say('arriving');
    }
    // The queue takes the files alone. upload.js draws into the elements that follow, and needs both to report the end.
    window.processFiles(files, plainRows, document.createElement('p'));
  }

  // ── Choose, photograph, drop ──
  table.addEventListener('click', (event) => {
    const pick = event.target.closest('[data-pick]');
    if (pick) document.getElementById(pick.dataset.pick).click();
  });
  ['files', 'photo'].forEach((id) => {
    document.getElementById(id).addEventListener('change', (event) => {
      const files = Array.from(event.target.files);
      event.target.value = ''; // so that the same file can be chosen again
      add(files);
    });
  });
  // The whole page takes files, so that a drop beside the surface does not open the file instead.
  const carriesFiles = (event) => event.dataTransfer?.types.includes('Files');
  document.addEventListener('dragover', (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    table.classList.add('over');
  });
  document.addEventListener('dragleave', (event) => {
    if (!event.relatedTarget) table.classList.remove('over');
  });
  document.addEventListener('drop', async (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    table.classList.remove('over');
    window.beginUploadSelection?.();
    add(await window.getFilesFromDataTransfer(event.dataTransfer));
  });

  // ── What the queue has drawn, in plain words ──
  let shown = '';
  function say(state) {
    if (state === shown) return;
    shown = state;
    [document.getElementById('busy-title').textContent, document.getElementById('busy-text').textContent] = texts[state];
    toHome.hidden = state === 'arriving';
  }

  const full = (id) => Number(document.getElementById(id).getAttribute('aria-valuenow')) === 100;
  const allSent = () => (direct ? shown !== 'arriving' : full('globalUploadQueueTransferProgress'));

  function follow() {
    if (summary.textContent === texts.empty && skipped.classList.contains('hidden')) {
      busy.classList.add('hidden'); // the list was cleared
      return;
    }
    if (!allSent()) say('arriving');
    else say(full('globalUploadQueueProcessingProgress') ? 'done' : 'sent');
  }
  if (direct) {
    document.getElementById('queue').hidden = true;
    document.getElementById('tidy').hidden = true;
    plainRows.hidden = false;
    window.addEventListener('allUploadsComplete', () => say('sent'));
  } else {
    new MutationObserver(follow).observe(document.getElementById('queue'), {
      subtree: true, childList: true, attributes: true, attributeFilter: ['aria-valuenow', 'class'],
    });
  }

  // ── On to the stack page, as soon as one of these files turns out to be a stack ──
  let looking = false;
  async function lookForStack() {
    if (looking) return;
    looking = true;
    let wait = 3000;
    const until = Date.now() + 15 * 60 * 1000;
    while (Date.now() < until) {
      await new Promise((resolve) => { setTimeout(resolve, wait); });
      wait = Math.min(wait * 1.25, 20000);
      if (document.hidden) continue;
      try {
        const { items } = await window.ui.api('/api/document-splits?review=open&limit=100');
        const stack = items.find((item) => item.can_review && uploaded.has(item.file_id));
        if (stack) {
          toStack.href = `/files/splits?scan=${encodeURIComponent(stack.file_id)}`;
          toStack.hidden = false;
          // Leaving while files are still being sent would stop them, so then the button has to do.
          if (allSent() && !document.querySelector('dialog[open]')) {
            location.assign(toStack.href);
            return;
          }
        }
      } catch { /* the next round asks again */ }
    }
    looking = false;
  }
  window.onDocuElevateUploadQueued = ({ fileId, state }) => {
    if (!fileId || state === 'duplicate') return;
    uploaded.add(fileId);
    lookForStack();
  };
})();
