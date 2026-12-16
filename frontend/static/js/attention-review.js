// IDs come from this page only. The server independently checks each selected item.
function reviewList(ids) {
  return {
    selected: [],
    editing: null,
    running: [],
    busy: false,
    failed: false,

    get allSelected() {
      return ids.length > 0 && this.selected.length === ids.length;
    },

    selectPage(checked) {
      this.selected = checked ? [...ids] : [];
    },

    async submit(path, body) {
      this.busy = true;
      this.failed = false;
      try {
        const response = await fetch('/api/' + path, {
          method: 'POST',
          ...(body && {
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          }),
        });
        if (!response.ok) throw new Error();
        return true;
      } catch {
        this.failed = true;
        return false;
      } finally {
        this.busy = false;
      }
    },

    async resolve(status, itemId) {
      if (this.busy || this.editing !== null) return;
      const path = itemId ? 'review-queue/' + itemId + '/resolve' : 'review-queue/bulk-resolve';
      const body = itemId ? { status } : { status, item_ids: this.selected };
      // Refresh counts and pull in the next pending item, even on the last page.
      if (await this.submit(path, body)) window.location.reload();
    },

    async reprocess(fileId, qualityLevel) {
      if (this.busy || this.editing !== null || this.running.includes(fileId)) return;
      const body = qualityLevel ? { quality_level: qualityLevel } : undefined;
      if (await this.submit('files/' + fileId + '/reprocess', body)) this.running.push(fileId);
    },
  };
}
