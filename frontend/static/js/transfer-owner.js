/* Hand documents to another member of a shared Tribe.
 *
 * window.openOwnerTransfer(fileIds, strings, onDone) opens a dialog, loads the
 * people the current user can hand documents to and posts the transfer.
 * All texts are set with textContent; names and server errors are untrusted.
 */
(function () {
  'use strict';

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, attrs[key]); });
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function headers(json) {
    var h = {};
    if (json) h['Content-Type'] = 'application/json';
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) h['X-CSRF-Token'] = meta.content;
    return h;
  }

  function fill(template, values) {
    return String(template).replace(/\{(\w+)\}/g, function (m, key) {
      return Object.prototype.hasOwnProperty.call(values, key) ? String(values[key]) : m;
    });
  }

  function buildDialog(t) {
    var dialog = el('dialog', { id: 'owner-transfer-dialog', 'aria-labelledby': 'owner-transfer-title' });
    dialog.style.cssText = 'max-width:28rem;width:calc(100% - 2rem);border:none;border-radius:0.75rem;padding:1.25rem;box-shadow:0 20px 40px rgba(0,0,0,0.2);';
    var form = el('form', { method: 'dialog' });
    form.appendChild(el('h2', { id: 'owner-transfer-title', style: 'font-size:1.1rem;font-weight:700;margin:0 0 0.5rem;' }, t.title));
    form.appendChild(el('p', { style: 'font-size:0.875rem;color:#4b5563;margin:0 0 1rem;' }, t.intro));

    var status = el('p', { id: 'owner-transfer-status', role: 'status', style: 'font-size:0.875rem;margin:0 0 0.75rem;' }, t.loading);
    form.appendChild(status);

    var fields = el('div', { id: 'owner-transfer-fields' });
    fields.style.display = 'none';
    var label = el('label', { for: 'owner-transfer-person', style: 'display:block;font-weight:600;font-size:0.875rem;margin-bottom:0.25rem;' }, t.person);
    var select = el('select', { id: 'owner-transfer-person', style: 'width:100%;padding:0.5rem;border:1px solid #d1d5db;border-radius:0.375rem;margin-bottom:1rem;' });
    fields.appendChild(label);
    fields.appendChild(select);

    var fieldset = el('fieldset', { style: 'border:none;padding:0;margin:0 0 1rem;' });
    fieldset.appendChild(el('legend', { style: 'font-weight:600;font-size:0.875rem;margin-bottom:0.25rem;' }, t.visibility));
    [['private', t.visibilityPrivate, true], ['tribe', t.visibilityTribe, false]].forEach(function (opt) {
      var row = el('label', { style: 'display:flex;gap:0.5rem;align-items:flex-start;font-size:0.875rem;margin-bottom:0.35rem;' });
      var radio = el('input', { type: 'radio', name: 'owner-transfer-visibility', value: opt[0] });
      radio.checked = opt[2];
      row.appendChild(radio);
      row.appendChild(el('span', {}, opt[1]));
      fieldset.appendChild(row);
    });
    fields.appendChild(fieldset);

    var deliverRow = el('label', { style: 'display:flex;gap:0.5rem;align-items:flex-start;font-size:0.875rem;margin-bottom:1rem;' });
    var deliver = el('input', { type: 'checkbox', id: 'owner-transfer-deliver' });
    deliver.checked = true;
    deliverRow.appendChild(deliver);
    deliverRow.appendChild(el('span', {}, t.deliver));
    fields.appendChild(deliverRow);
    form.appendChild(fields);

    var buttons = el('div', { style: 'display:flex;justify-content:flex-end;gap:0.5rem;' });
    var cancel = el('button', { type: 'button', class: 'action-btn btn-secondary' }, t.cancel);
    var confirm = el('button', { type: 'button', class: 'action-btn btn-primary', id: 'owner-transfer-confirm' }, t.confirm);
    confirm.disabled = true;
    buttons.appendChild(cancel);
    buttons.appendChild(confirm);
    form.appendChild(buttons);
    dialog.appendChild(form);

    cancel.addEventListener('click', function () { dialog.close(); });
    dialog.addEventListener('close', function () { dialog.remove(); });
    return { dialog: dialog, status: status, fields: fields, select: select, deliver: deliver, confirm: confirm };
  }

  function fillTargets(ui, targets, t) {
    if (!targets.length) {
      ui.status.textContent = t.noTargets;
      return [];
    }
    var groups = {};
    targets.forEach(function (target, index) {
      if (!groups[target.tribe_id]) {
        groups[target.tribe_id] = el('optgroup', { label: target.tribe_name });
        ui.select.appendChild(groups[target.tribe_id]);
      }
      groups[target.tribe_id].appendChild(el('option', { value: String(index) }, target.name));
    });
    ui.status.textContent = '';
    ui.fields.style.display = 'block';
    ui.confirm.disabled = false;
    return targets;
  }

  window.openOwnerTransfer = function (fileIds, t, onDone) {
    if (!fileIds || !fileIds.length) return;
    var ui = buildDialog(t);
    document.body.appendChild(ui.dialog);
    ui.dialog.showModal();
    var targets = [];

    fetch('/api/files/owner-transfer/targets', { headers: headers(false) })
      .then(function (response) {
        if (!response.ok) throw new Error(t.loadFailed);
        return response.json();
      })
      .then(function (data) { targets = fillTargets(ui, data.targets || [], t); })
      .catch(function (error) { ui.status.textContent = error.message; });

    ui.confirm.addEventListener('click', function () {
      var target = targets[parseInt(ui.select.value, 10)];
      if (!target) return;
      var checked = ui.dialog.querySelector('input[name="owner-transfer-visibility"]:checked');
      var visibility = checked ? checked.value : 'private';
      ui.confirm.disabled = true;
      fetch('/api/files/owner-transfer', {
        method: 'POST',
        headers: headers(true),
        body: JSON.stringify({
          file_ids: fileIds,
          user_id: target.user_id,
          tribe_id: target.tribe_id,
          visibility: visibility,
          deliver: ui.deliver.checked
        })
      })
        .then(function (response) {
          return response.json().catch(function () { return {}; }).then(function (data) {
            if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : response.statusText);
            return data;
          });
        })
        .then(function (data) {
          ui.status.textContent = fill(t.done, { count: data.moved_count, name: target.name });
          ui.dialog.close();
          if (onDone) onDone({ visibility: visibility, count: data.moved_count, name: target.name });
        })
        .catch(function (error) {
          ui.confirm.disabled = false;
          ui.status.textContent = fill(t.failed, { error: error.message });
        });
    });
  };
})();
