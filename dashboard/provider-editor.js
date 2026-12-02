'use strict';

(() => {
  const byId = id => document.getElementById(id);
  const open = byId('open-provider-editor');
  if (open.hidden) return;

  const control = name => byId('provider-editor-' + name);
  const dialog = byId('provider-editor');
  const fields = control('fields');
  const family = control('family');
  const rows = control('rows');
  const scroll = control('scroll');
  const status = control('status');
  const save = control('save');
  const discard = control('discard');
  const results = control('results');
  const announcement = control('announcement');
  const api = '/api/providers';
  let saved = [];
  let draft = [];
  let removed = [];
  let nextId = 0;
  let busy = false;
  let partial = false;
  let statusTimer;
  let drag;

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function button(text, action) {
    const node = element('button', text, 'button');
    node.type = 'button';
    node.dataset.action = action;
    return node;
  }

  const baseline = () => saved.find(entry => entry.family === family.value)?.providers || [];
  const activeNames = list => list.filter(row => row.enabled).map(row => row.name);

  function payload() {
    const original = baseline();
    const retained = new Set(draft.map(row => row.original?.name));
    const set = [];
    for (const row of draft) {
      const name = row.name.trim();
      const baseUrl = row.base_url.trim();
      if (!row.original) {
        set.push({name, base_url: baseUrl, enabled: row.enabled, api_key: row.key, add: true});
        continue;
      }
      const edit = {name: row.original.name};
      if (name !== row.original.name) edit.new_name = name;
      if (baseUrl !== row.original.base_url) edit.base_url = baseUrl;
      if (row.enabled !== row.original.enabled) edit.enabled = row.enabled;
      if (row.key) edit.api_key = row.key;
      if (Object.keys(edit).length > 1) set.push(edit);
    }
    const remove = original.filter(row => !retained.has(row.name)).map(row => row.name);
    const order = activeNames(draft).map(name => name.trim());
    const result = {family: family.value};
    if (set.length) result.set = set;
    if (remove.length) result.remove = remove;
    if (JSON.stringify(order) !== JSON.stringify(activeNames(original))) result.order = order;
    return result;
  }

  const dirty = () => partial || Object.keys(payload()).length > 1;

  function showStatus(text, transient = false) {
    clearTimeout(statusTimer);
    status.textContent = text;
    if (transient) statusTimer = setTimeout(() => { status.textContent = ''; }, 5000);
  }

  function updateControls({updateStatus = true} = {}) {
    const changed = dirty();
    const hasEnabled = draft.some(row => row.enabled);
    fields.disabled = busy || partial || !family.value;
    family.disabled = changed;
    control('family-hint').hidden = !changed;
    discard.disabled = busy || !changed;
    save.disabled = busy || !changed || !hasEnabled;
    save.textContent = 'Save';
    if (!updateStatus) return;
    if (!hasEnabled && (changed || draft.length)) showStatus('Enable at least one provider.');
    else showStatus(changed ? 'Unsaved changes' : '');
  }

  function showResults(value) {
    const labels = {
      ok: 'OK', unchanged: 'Unchanged', unreachable: 'Unreachable', timeout: 'Timed out',
      invalid_response: 'Invalid response', failed: 'Failed', conflict: 'Conflict',
      unsupported: 'Unsupported',
    };
    results.replaceChildren(...(value.results || []).map(result =>
      element('li', result.target + ' · ' + (labels[result.status] || result.status))));
    results.hidden = !results.childElementCount;
  }

  function field(row, cell, key, title) {
    const id = 'provider-' + row.id + '-' + key;
    const label = element('label', title);
    label.htmlFor = id;
    const input = element('input');
    input.id = id;
    input.dataset.field = key;
    input.autocomplete = 'off';
    input.spellcheck = false;
    input.type = key === 'key' ? 'password' : 'text';
    input.setAttribute('aria-label', title);
    input.value = row[key] || '';
    if (key === 'base_url') {
      input.placeholder = 'https://…';
      input.inputMode = 'url';
    }
    const error = element('small');
    error.id = id + '-error';
    error.dataset.error = key;
    error.hidden = true;
    input.setAttribute('aria-describedby', error.id);
    cell.append(label, input, error);
    return input;
  }

  function renderRow(row, index) {
    const tr = element('tr', undefined, row.enabled ? '' : 'key-inactive');
    tr.dataset.row = row.id;
    const cells = Array.from({length: 7}, () => element('td'));
    tr.append(...cells);
    const handle = button('⠿', 'drag');
    handle.setAttribute('aria-roledescription', 'sortable');
    cells[0].append(handle);
    cells[1].dataset.position = '';

    const enabledLabel = element('label');
    const enabled = element('input');
    enabled.type = 'checkbox';
    enabled.dataset.field = 'enabled';
    enabled.checked = row.enabled;
    enabledLabel.append(enabled, element('span', 'Enabled'));
    cells[2].append(enabledLabel);
    field(row, cells[3], 'name', 'Name');
    field(row, cells[4], 'base_url', 'Endpoint');
    if (row.replacing) {
      const input = field(row, cells[5], 'key', 'API key');
      const hint = element('small');
      hint.id = input.id + '-hint';
      input.setAttribute('aria-describedby', input.getAttribute('aria-describedby') + ' ' + hint.id);
      if (row.original) {
        hint.append('Current: ', element('code', row.key_preview || '**'), '. Leave blank to keep this key.');
        cells[5].append(hint, button('Cancel', 'cancel-key'));
      } else {
        hint.textContent = 'New backup rows require a key.';
        cells[5].append(hint);
      }
    } else {
      cells[5].append(element('code', row.key_preview || '**'), button('Replace key', 'replace-key'));
    }
    const tools = element('div');
    const up = button('↑', 'up');
    const down = button('↓', 'down');
    // Keep a moved button focusable, including when it reaches a boundary.
    up.setAttribute('aria-disabled', index === 0);
    down.setAttribute('aria-disabled', index === draft.length - 1);
    tools.append(up, down, button('×', 'remove'));
    cells[6].append(tools);
    return tr;
  }

  function labelRows() {
    let position = 0;
    for (const [index, row] of draft.entries()) {
      const tr = rows.querySelector('[data-row="' + row.id + '"]');
      const name = row.name.trim() || 'provider ' + (index + 1);
      tr.classList.toggle('key-inactive', !row.enabled);
      tr.querySelector('[data-position]').textContent = row.enabled ? ++position : '–';
      for (const [action, label] of Object.entries({
        drag: 'Reorder ', up: 'Move up ', down: 'Move down ', remove: 'Remove ',
        'replace-key': 'Replace key for ', 'cancel-key': 'Cancel key replacement for ',
      })) tr.querySelector('[data-action="' + action + '"]')?.setAttribute('aria-label', label + name);
      tr.querySelector('[data-field="enabled"]').setAttribute('aria-label', 'Enabled, ' + name);
    }
  }

  function render(focusRow, selector) {
    clearDrag();
    const displayed = draft.map(renderRow);
    for (const entry of removed) {
      const tr = element('tr');
      tr.dataset.undo = '';
      const cell = element('td', undefined, 'muted');
      cell.colSpan = 7;
      const undo = button('Undo', 'undo');
      undo.dataset.id = entry.row.id;
      cell.append((entry.row.name.trim() || 'Provider') + ' removed ', undo);
      tr.append(cell);
      displayed.splice(Math.min(entry.index, displayed.length), 0, tr);
    }
    rows.replaceChildren(...displayed);
    labelRows();
    updateControls();
    if (selector) {
      const target = rows.querySelector('[data-row="' + focusRow + '"]')?.querySelector(selector) ||
        rows.querySelector('[data-id="' + focusRow + '"]');
      (target || control('add')).focus({preventScroll: true});
      target?.scrollIntoView({block: 'nearest'});
    }
  }

  function reset() {
    partial = false;
    removed = [];
    draft = baseline().map(original => ({
      ...original, original, id: ++nextId, replacing: false, key: '',
    }));
    render();
  }

  function loadFamilies(value, selected) {
    saved = value.families;
    family.replaceChildren(...saved.map(entry => {
      const option = element('option', entry.family[0].toUpperCase() + entry.family.slice(1));
      option.value = entry.family;
      return option;
    }));
    if (saved.some(entry => entry.family === selected)) family.value = selected;
    reset();
  }

  async function request(edit) {
    const response = await fetch(api, edit ? {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(edit),
    } : {});
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || 'Provider settings could not be processed.');
    return value;
  }

  async function load(selected) {
    busy = true;
    fields.disabled = true;
    showStatus('Loading…');
    try {
      const value = await request();
      busy = false;
      loadFamilies(value, selected);
      showResults(value);
      if (!value.complete) showStatus('Some provider settings are unavailable.');
    } catch {
      busy = false;
      showStatus('Provider settings could not be loaded.');
    }
  }

  function close() {
    if (busy) return;
    if (dirty()) showStatus('Unsaved changes. Save or Discard.');
    else dialog.close();
  }

  function markInvalid(row, key, text) {
    const tr = rows.querySelector('[data-row="' + row.id + '"]');
    const input = tr.querySelector('[data-field="' + key + '"]');
    const error = tr.querySelector('[data-error="' + key + '"]');
    if (text) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
    error.textContent = text;
    error.hidden = !text;
    return text ? input : null;
  }

  function validate() {
    let first = null;
    const names = draft.map(row => row.name.trim().toLowerCase());
    const originals = new Set(baseline().map(row => row.name.toLowerCase()));
    for (const [index, row] of draft.entries()) {
      const name = row.name.trim();
      const endpoint = row.base_url.trim();
      let nameError = '';
      let endpointError = '';
      if (!/^[a-z0-9_]{1,40}$/i.test(name)) nameError = 'Use 1–40 letters, digits or underscores.';
      else if (names.indexOf(names[index]) !== names.lastIndexOf(names[index])) nameError = 'Provider names must be unique.';
      else if (names[index] !== row.original?.name.toLowerCase() && originals.has(names[index])) {
        nameError = 'Save changes to the original provider before reusing this name.';
      }
      if (!row.original || endpoint !== row.original.base_url) {
        try {
          const url = new URL(endpoint);
          if (!/^https:\/\/[^/\s]/i.test(endpoint) || url.protocol !== 'https:' || /[@?#\\\s]/.test(endpoint)) throw Error();
        } catch {
          endpointError = 'Enter an HTTPS endpoint without credentials, a query or a fragment.';
        }
      }
      const errors = [markInvalid(row, 'name', nameError), markInvalid(row, 'base_url', endpointError)];
      if (row.replacing) {
        const key = row.key;
        let keyError = '';
        if (!row.original && !key.trim()) keyError = 'Enter an API key.';
        else if (key && (!key.trim() || key.length > 8192 || /[\x00-\x0d\x1c-\x1e\x85\u2028\u2029]/.test(key))) {
          keyError = 'Enter a single-line API key of at most 8,192 characters.';
        }
        errors.push(markInvalid(row, 'key', keyError));
      }
      first ||= errors.find(Boolean);
    }
    first?.focus();
    return !first;
  }

  function move(row, destination, selector) {
    const source = draft.indexOf(row);
    if (source === destination || destination < 0 || destination >= draft.length) return;
    draft.splice(source, 1);
    draft.splice(destination, 0, row);
    render(row.id, selector);
    announcement.textContent = (row.name.trim() || 'Provider') + ', moved to position ' +
      (destination + 1) + ' of ' + draft.length + '.';
  }

  open.addEventListener('click', () => {
    dialog.showModal();
    load(family.value);
  });
  control('close').addEventListener('click', close);
  dialog.addEventListener('cancel', event => { event.preventDefault(); close(); });
  dialog.addEventListener('close', () => {
    clearDrag();
    rows.replaceChildren();
    draft = [];
    removed = [];
  });
  family.addEventListener('change', reset);
  discard.addEventListener('click', () => {
    if (partial) {
      reset();
      load(family.value);
    } else {
      reset();
    }
    family.focus();
  });
  control('add').addEventListener('click', () => {
    const row = {id: ++nextId, name: '', base_url: '', enabled: true, replacing: true, key: ''};
    draft.push(row);
    render(row.id, '[data-field="name"]');
  });
  rows.addEventListener('input', event => {
    const input = event.target;
    const row = draft.find(item => item.id === Number(input.closest('[data-row]')?.dataset.row));
    const key = input.dataset.field;
    if (!row || !key) return;
    row[key] = key === 'enabled' ? input.checked : input.value;
    if (key !== 'enabled') markInvalid(row, key, '');
    labelRows();
    updateControls();
  });
  rows.addEventListener('click', event => {
    const action = event.target.dataset.action;
    if (action === 'undo') {
      const index = removed.findIndex(entry => entry.row.id === Number(event.target.dataset.id));
      const [entry] = removed.splice(index, 1);
      draft.splice(entry.index, 0, entry.row);
      render(entry.row.id, '[data-action="remove"]');
      return;
    }
    const index = draft.findIndex(item => item.id === Number(event.target.closest('[data-row]')?.dataset.row));
    const row = draft[index];
    if (!row) return;
    if (action === 'up' || action === 'down') {
      move(row, index + (action === 'up' ? -1 : 1), '[data-action="' + action + '"]');
    } else if (action === 'remove') {
      row.key = '';
      removed.push({row, index});
      draft.splice(index, 1);
      render(row.id, '[data-id="' + row.id + '"]');
    } else if (action === 'replace-key' || action === 'cancel-key') {
      row.replacing = action === 'replace-key';
      row.key = '';
      render(row.id, row.replacing ? '[data-field="key"]' : '[data-action="replace-key"]');
    }
  });
  rows.addEventListener('keydown', event => {
    if (!event.altKey || !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
    const index = draft.findIndex(item => item.id === Number(event.target.closest('[data-row]')?.dataset.row));
    if (index < 0) return;
    const field = event.target.dataset.field;
    const action = event.target.dataset.action;
    if (!field && !action) return;
    event.preventDefault();
    move(draft[index], index + (event.key === 'ArrowUp' ? -1 : 1),
      field ? '[data-field="' + field + '"]' : '[data-action="' + action + '"]');
  });

  function rowCenter(tr) {
    const box = tr.getBoundingClientRect();
    return box.top + box.height / 2;
  }

  function updateDrop(y) {
    const candidates = [...rows.querySelectorAll('[data-row]')].filter(tr => tr !== drag.tr);
    const before = candidates.find(tr => y + drag.centerOffset < rowCenter(tr));
    drag.marker?.removeAttribute('data-drop');
    drag.marker = before || candidates.at(-1);
    drag.marker?.setAttribute('data-drop', before ? 'before' : 'after');
    drag.index = before ? candidates.indexOf(before) : candidates.length;
  }

  function updateDrag() {
    const bounds = scroll.getBoundingClientRect();
    if (drag.y < bounds.top + 24) scroll.scrollTop -= 10;
    if (drag.y > bounds.bottom - 24) scroll.scrollTop += 10;
    updateDrop(drag.y);
    drag.frame = requestAnimationFrame(updateDrag);
  }

  function clearDrag() {
    if (!drag) return;
    const {tr, frame, marker} = drag;
    drag = null;
    cancelAnimationFrame(frame);
    delete tr.dataset.dragging;
    marker?.removeAttribute('data-drop');
  }

  rows.addEventListener('pointerdown', event => {
    if (event.target.dataset.action !== 'drag' || event.button !== 0 || drag || busy || partial) return;
    const tr = event.target.closest('[data-row]');
    event.target.setPointerCapture(event.pointerId);
    drag = {tr, row: draft.find(row => row.id === Number(tr.dataset.row)),
      pointer: event.pointerId, y: event.clientY, start: event.clientY,
      centerOffset: rowCenter(tr) - event.clientY};
  });
  rows.addEventListener('pointermove', event => {
    if (drag?.pointer !== event.pointerId) return;
    drag.y = event.clientY;
    if (!drag.frame && Math.abs(drag.y - drag.start) >= 4) {
      drag.tr.dataset.dragging = '';
      updateDrag();
    }
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) rows.addEventListener(type, event => {
    if (drag?.pointer !== event.pointerId) return;
    const dropped = type === 'pointerup' && drag.frame;
    if (dropped) updateDrop(event.clientY);
    const {row, index} = drag;
    clearDrag();
    if (dropped) move(row, index, '[data-action="drag"]');
  });

  control('form').addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled || (!partial && !validate())) return;
    const edit = payload();
    busy = true;
    updateControls({updateStatus: false});
    save.textContent = 'Saving…';
    showStatus('Saving…');
    try {
      const value = await request(edit);
      busy = false;
      showResults(value);
      if (value.complete) {
        loadFamilies(value, edit.family);
        showStatus('Saved.', true);
        family.focus();
      } else {
        // Reapply the same draft on retry, or reload the actual fleet on Discard.
        partial = true;
        updateControls({updateStatus: false});
        showStatus(value.error || 'Save incomplete. Save again to retry, or Discard to reload.');
        save.focus();
      }
    } catch (error) {
      busy = false;
      updateControls({updateStatus: false});
      showStatus(error instanceof SyntaxError ? 'Provider settings could not be saved.' : error.message);
    }
  });
  window.addEventListener('beforeunload', event => {
    if (!dialog.open || !dirty()) return;
    event.preventDefault();
    event.returnValue = '';
  });
})();
