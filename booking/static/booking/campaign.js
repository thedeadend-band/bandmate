(() => {
  const all = document.getElementById('select-visible');
  if (!all) return;
  const form = all.form;
  const choices = [...form.querySelectorAll('input[name="locations"], input[name="drafts"]')];
  const buttons = form.querySelectorAll('button[name="action"]');
  const filters = document.getElementById('campaign-filters');
  const templates = [...form.querySelectorAll('[data-template]')];
  const pager = form.querySelector('[data-client-pagination]');
  const visible = input => !input.disabled && !input.closest('tr').hidden;

  function updateSelection() {
    const matches = choices.filter(input => !input.disabled);
    const selected = matches.filter(input => input.checked);
    const current = matches.filter(visible);
    const available = matches.filter(input => !input.closest('tr').hasAttribute('data-filtered'));
    all.disabled = current.length === 0;
    all.checked = !all.disabled && current.every(input => input.checked);
    all.indeterminate = !all.checked && current.some(input => input.checked);
    document.getElementById('selection-count').textContent =
      selected.length + ' selected · ' + available.length + ' available';
    if (!filters) {
      buttons.forEach(button => {
        button.hidden = !matches.length;
        button.disabled = !selected.length;
      });
      return;
    }
    document.getElementById('no-matches').hidden = available.length > 0;
    const types = new Set();
    const emails = new Set();
    const duplicates = new Set();
    for (const input of selected) {
      const { kind, email } = input.closest('tr').dataset;
      types.add(kind);
      if (emails.has(email)) duplicates.add(email);
      emails.add(email);
    }
    const warning = document.getElementById('duplicate-warning');
    warning.hidden = !duplicates.size;
    warning.textContent = duplicates.size ? 'Choose just one location for each shared address. ' +
      [...duplicates].join(', ') : '';
    buttons.forEach(button => { button.disabled = !selected.length || duplicates.size > 0; });
    const custom = new Set(types);
    for (const panel of templates) {
      const kind = panel.dataset.template;
      panel.hidden = !types.has(kind);
      const dropdown = panel.querySelector('select');
      dropdown.disabled = panel.hidden;
      if (dropdown.value) custom.delete(kind);
    }
    document.getElementById('custom-message').hidden = types.size > 0 && !custom.size;
  }

  all.addEventListener('change', () => {
    for (const input of choices) if (visible(input)) input.checked = all.checked;
    updateSelection();
  });
  form.addEventListener('change', updateSelection);
  pager.addEventListener('tablepagechange', updateSelection);
  if (!filters) {
    updateSelection();
    return;
  }

  const { type, miles, contacted, date, zone } = form.elements;
  const search = document.getElementById('audience-search');
  document.getElementById('campaign-search').hidden = false;
  search.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing) event.preventDefault();
  });
  zone.value = Intl.DateTimeFormat().resolvedOptions().timeZone;
  function localDay(iso) {
    if (!iso || iso.length === 10) return iso;
    const stamp = new Date(iso);
    return [stamp.getFullYear(), stamp.getMonth() + 1, stamp.getDate()]
      .map(part => String(part).padStart(2, '0')).join('-');
  }
  const rows = choices.map(input => {
    const row = input.closest('tr');
    const { name, type, contact, channels, miles, last } = row.dataset;
    return {
      row, input, name, type, contact, day: localDay(last) || null,
      searchText: row.textContent.toLowerCase(),
      contact_info: Number(channels), distance: miles === '' ? null : Number(miles),
      get selected() { return Number(input.checked); }
    };
  });

  const audience = all.closest('.campaign-audience');
  const body = audience.querySelector('tbody');
  const headers = audience.querySelectorAll('[data-sort]');
  const order = document.getElementById('audience-order');
  const direction = document.getElementById('audience-direction');
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  let sortKey;
  let descending;

  function sortRows(key) {
    descending = key === sortKey ? !descending : key === 'selected';
    sortKey = key;
    rows.sort((a, b) => {
      const left = a[key], right = b[key];
      // Keep unknown distances and never-contacted locations last in both directions.
      let result = 0;
      if (left !== right) {
        if (left === null) return 1;
        if (right === null) return -1;
        result = typeof left === 'number' ? left - right : collator.compare(left, right);
      }
      return (descending ? -result : result) || collator.compare(a.name, b.name);
    });
    // Move the original controls so selected locations and filters stay intact.
    body.append(...rows.map(item => item.row));
    pager.dispatchEvent(new Event('rowschanged'));
    const arrow = descending ? '↓' : '↑';
    for (const header of headers) {
      const active = header.dataset.sort === key;
      header.querySelector('span').textContent = active ? arrow : '↕';
      if (active) header.parentElement.setAttribute('aria-sort', descending ? 'descending' : 'ascending');
      else header.parentElement.removeAttribute('aria-sort');
    }
    order.value = key;
    direction.textContent = arrow;
    direction.setAttribute('aria-label', descending ? 'Sort ascending' : 'Sort descending');
  }
  headers.forEach(header => header.addEventListener('click', () => sortRows(header.dataset.sort)));
  order.addEventListener('change', () => sortRows(order.value));
  direction.addEventListener('click', () => sortRows(sortKey));
  order.parentElement.hidden = false;
  sortRows('name');

  function filterRows() {
    const mode = contacted.value;
    const terms = search.value.trim().toLowerCase().split(/\s+/);
    date.disabled = !['before', 'since'].includes(mode);
    date.required = !date.disabled;
    document.getElementById('date-filter').hidden = date.disabled;
    for (const { row, input, day, searchText } of rows) {
      const distance = row.dataset.miles;
      const match = (!type.value || row.dataset.kind === type.value)
        && (!miles?.value || (distance !== '' && Number(distance) <= miles.valueAsNumber))
        && (!mode || (mode === 'never' ? !day : day &&
          (!date.value || (mode === 'before' ? day < date.value : day >= date.value))));
      // A name search only narrows the view. Keep checked recipients in the campaign.
      input.disabled = !match;
      row.hidden = !match || !terms.every(term => searchText.includes(term));
      row.toggleAttribute('data-filtered', row.hidden);
      if (!match) input.checked = false;
    }
    pager.dispatchEvent(new Event('rowschanged'));
  }
  filters.addEventListener('input', filterRows);
  document.getElementById('clear-filters').addEventListener('click', () => {
    for (const field of [search, type, miles, contacted, date]) if (field) field.value = '';
    filterRows();
  });
  window.addEventListener('pageshow', filterRows);
  filterRows();
})();
