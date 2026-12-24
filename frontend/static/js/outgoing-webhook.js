/**
 * Form of a webhook destination (#1558): headers, examples, preview, signing key, log and resend.
 *
 * outgoingWebhookForm(i18n) returns state and methods that integrationsDashboard() mixes into its own object, so
 * "this" is the whole page: this.form, this.editingIntegration and this.showAlert come from there. Text from the
 * server only goes through x-text.
 */
function outgoingWebhookForm(i18n) {
  let nextKey = 1;

  return {
    webhookI18n: i18n,
    webhook: {
      presets: [], headers: [], preview: '', previewFile: false, error: '', busy: false,
      calls: [], hours: 24, failedOnly: false, plan: null,
      newKey: '', newKeyName: '', newKeyOverlap: false, keyCopied: false,
    },

    webhookDefaults() {
      return {
        url: '', method: 'POST', event: 'document.processed', content_type: 'application/json',
        template: '', include_text: false, file_mode: 'none', link_days: 7,
      };
    },

    isTribeWebhook() {
      return this.form.integration_type === 'OUTGOING_WEBHOOK' && this.form.config.scope === 'tribe';
    },

    setWebhookScope(tribeId) {
      this.setSourceScope(tribeId);
      if (tribeId) this.projectIds = [];
    },

    addWebhookHeader(name, stored = false) {
      this.webhook.headers.push({ key: nextKey++, name, value: '', stored });
    },

    // The page calls this whenever the form for this type opens.
    async loadWebhookForm() {
      Object.assign(this.webhook, {
        headers: [], preview: '', previewFile: false, error: '', calls: [], hours: 24, failedOnly: false, plan: null,
      });
      (this.form.config.header_names || []).forEach(name => this.addWebhookHeader(name, true));
      this.loadWebhookCalls();
      if (this.webhook.presets.length) return;
      try {
        const resp = await fetch('/api/integrations/webhook/presets', { headers: authHeaders(false) });
        if (resp.ok) this.webhook.presets = await resp.json();
      } catch (err) {
        console.error('Failed to load webhook examples', err);
      }
    },

    useWebhookPreset(key) {
      const preset = this.webhook.presets.find(item => item.key === key);
      if (!preset) return;
      const current = this.form.config;
      if ((current.template || '').trim() && !window.confirm(i18n.presetReplace)) return;
      const { url, method, event, include_text, link_days } = current;
      Object.assign(current, this.webhookDefaults(), { url, method, event, include_text, link_days }, preset.config);
      preset.headers
        .filter(name => !this.webhook.headers.some(h => h.name.toLowerCase() === name.toLowerCase()))
        .forEach(name => this.addWebhookHeader(name));
      this.webhook.preview = '';
    },

    webhookCredentials() {
      const headers = {};
      this.webhook.headers.filter(h => h.name || h.value).forEach(h => { headers[h.name] = h.value; });
      return { headers };
    },

    // Returns the parsed answer, or null after showing what went wrong.
    async callWebhookApi(path, body) {
      this.webhook.busy = true;
      this.webhook.error = '';
      try {
        const resp = await fetch(`/api/integrations/${path}`, {
          method: 'POST', headers: authHeaders(true), body: JSON.stringify(body || {}),
        });
        const data = await resp.json();
        if (resp.ok) return data;
        this.webhook.error = typeof data.detail === 'string' ? data.detail : i18n.actionFailed;
      } catch (err) {
        this.webhook.error = i18n.actionFailed;
      } finally {
        this.webhook.busy = false;
      }
      return null;
    },

    async previewWebhook() {
      this.webhook.preview = '';
      this.webhook.previewFile = false;
      const data = await this.callWebhookApi('webhook/preview', { config: this.form.config });
      if (!data) return;
      this.webhook.preview = data.body;
      this.webhook.previewFile = data.with_file;
    },

    showWebhookKey(name, key, overlap) {
      Object.assign(this.webhook, { newKey: key, newKeyName: name, newKeyOverlap: overlap, keyCopied: false });
    },

    async replaceWebhookKey() {
      if (!window.confirm(i18n.keyReplaceConfirm)) return;
      const { id, name } = this.editingIntegration;
      const data = await this.callWebhookApi(`${id}/signing-key`);
      if (data) this.showWebhookKey(name, data.signing_key, true);
    },

    async copyWebhookKey() {
      try {
        await navigator.clipboard.writeText(this.webhook.newKey);
        this.webhook.keyCopied = true;
      } catch (err) {
        document.getElementById('webhook-new-key').focus();
      }
    },

    async loadWebhookCalls() {
      if (!this.editingIntegration) return;
      try {
        const resp = await fetch(`/api/integrations/${this.editingIntegration.id}/calls`, { headers: authHeaders(false) });
        if (resp.ok) this.webhook.calls = await resp.json();
      } catch (err) {
        console.error('Failed to load webhook calls', err);
      }
    },

    webhookCallStatus(call) {
      const text = i18n[`call_${call.status}`] || call.status;
      return call.response_status ? `${text} (HTTP ${call.response_status})` : text;
    },

    async resendWebhook(apply) {
      this.webhook.plan = await this.callWebhookApi(`${this.editingIntegration.id}/resend`, {
        hours: this.webhook.hours || 24, only_failed: this.webhook.failedOnly, apply,
      });
    },

    webhookPlanText() {
      const plan = this.webhook.plan;
      if (!plan) return '';
      return plan.dry_run
        ? i18n.resendPlan.replace('__n__', plan.documents)
        : i18n.resendDone.replace('__n__', plan.queued);
    },
  };
}
