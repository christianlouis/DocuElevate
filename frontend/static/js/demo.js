// Demo page (#1534): shows the steps of a sample stack one after the other, then asks the server for the result.
function demoPage() {
  return {
    busy: false, error: '', files: [], added: [],

    init() {
      this.files = Array.from(document.querySelectorAll('tr[data-initial]'));
    },

    async scan(key) {
      if (this.busy) return;
      this.busy = true;
      this.error = '';
      const steps = Array.from(document.querySelectorAll('[data-steps="' + key + '"] [data-step]'));
      steps.forEach((step) => step.classList.remove('bg-green-100', 'text-green-800'));
      try {
        const request = fetch('/demo/scan/' + encodeURIComponent(key), { method: 'POST' });
        for (const step of steps) {
          await new Promise((resolve) => setTimeout(resolve, 600));
          step.classList.add('bg-green-100', 'text-green-800');
        }
        const response = await request;
        if (!response.ok) throw new Error();
        const data = await response.json();
        this.added = this.added.concat(data.files || []);
        this.files = this.files.concat(data.files || []);
      } catch {
        this.error = this.$root.dataset.error;
      } finally {
        this.busy = false;
      }
    },
  };
}
