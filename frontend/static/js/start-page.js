/**
 * Start page (index.html): setup checklist and review items.
 *
 * Both components are used through Alpine (`x-data`). Text is rendered by the
 * server; nothing here writes HTML.
 */

/**
 * Setup checklist for a new account.
 *
 * @param {boolean} serverState - true when the state is stored in the user's
 *   profile; false when there is no account (authentication switched off), in
 *   which case this browser remembers it.
 * @param {boolean} onlyResultOpen - true when "look at the result" is the last open step.
 */
function startChecklist(serverState, onlyResultOpen) {
  const STORAGE_KEY = 'docuelevate.startChecklist';

  function readLocal() {
    try {
      const parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}');
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (e) {
      return {};
    }
  }

  function remember(action) {
    if (serverState) {
      fetch('/api/onboarding/start-checklist', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: action }),
        keepalive: true,
      }).catch(function () {
        /* The checklist comes back on the next visit; nothing is lost. */
      });
      return;
    }
    const state = readLocal();
    state[action] = true;
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (e) {
      /* Private mode: the checklist simply stays visible. */
    }
  }

  const local = serverState ? {} : readLocal();
  return {
    hidden: local.dismiss === true || (onlyResultOpen && local.result_viewed === true),
    dismiss() {
      this.hidden = true;
      remember('dismiss');
    },
    resultOpened() {
      remember('result_viewed');
    },
  };
}

/**
 * One document that waits for review: "mark as reviewed" resolves the item.
 *
 * @param {number} itemId - id of the review item.
 */
function startReviewItem(itemId) {
  return {
    done: false,
    busy: false,
    failed: false,
    resolve() {
      this.busy = true;
      this.failed = false;
      fetch('/api/review-queue/' + encodeURIComponent(itemId) + '/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'resolved' }),
      })
        .then((response) => {
          if (!response.ok) {
            throw new Error('resolve failed');
          }
          this.done = true;
        })
        .catch(() => {
          this.failed = true;
        })
        .finally(() => {
          this.busy = false;
        });
    },
  };
}
