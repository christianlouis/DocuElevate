// Only send changed fields. Sending the entire form would freeze AI suggestions
// that the user never corrected on subsequent processing runs.
function metadataForm(fileId, initial) {
  const original = {};
  for (const [field, value] of Object.entries(initial)) {
    original[field] = Array.isArray(value) ? value.join(', ') : String(value ?? '').trim();
  }
  if (!/^\d{4}-\d{2}-\d{2}$/.test(original.date)) original.date = '';

  return {
    values: { ...original },
    saving: false,
    error: '',
    get changed() {
      return Object.keys(original).some(key => this.values[key].trim() !== original[key]);
    },
    async save(refile) {
      if (this.saving) return;
      const patch = {};
      for (const [field, value] of Object.entries(this.values)) {
        const text = value.trim();
        if (text !== original[field]) {
          patch[field] = field === 'tags' ? text.split(',').map(tag => tag.trim()).filter(Boolean) : text;
        }
      }

      const url = '/api/files/' + fileId;
      let saved = false;
      this.saving = true;
      this.error = '';
      try {
        if (Object.keys(patch).length) {
          const response = await fetch(url + '/metadata', {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(patch),
          });
          if (!response.ok) {
            this.error = response.status === 422 ? 'invalid' : 'save';
            return;
          }
          await response.json();
        } else if (!refile) {
          return;
        }
        saved = true;
        if (refile) {
          const response = await fetch(url + '/refile', { method: 'POST' });
          if (!response.ok) {
            this.error = 'refile';
            return;
          }
          await response.json();
        }
        this.$dispatch('metadata-saved', { fileId, refile });
      } catch {
        this.error = saved ? 'refile' : 'save';
      } finally {
        this.saving = false;
      }
    },
  };
}
