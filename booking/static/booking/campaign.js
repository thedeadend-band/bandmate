(() => {
  const all = document.getElementById('select-visible');
  if (!all) return;
  const form = all.form;
  const choices = [...form.querySelectorAll('input[name="locations"], input[name="drafts"]')];
  const buttons = form.querySelectorAll('button[name="action"]');
  const filters = document.getElementById('campaign-filters');
  const templates = [...form.querySelectorAll('[data-template]')];

  function updateSelection() {
    const matches = choices.filter(input => !input.disabled);
    const selected = matches.filter(input => input.checked);
    all.disabled = matches.length === 0;
    all.checked = !all.disabled && selected.length === matches.length;
    all.indeterminate = selected.length > 0 && !all.checked;
    if (!filters) {
      buttons.forEach(button => {
        button.hidden = !matches.length;
        button.disabled = !selected.length;
      });
      return;
    }
    document.getElementById('selection-count').textContent =
      selected.length + ' selected · ' + matches.length + ' available';
    document.getElementById('no-matches').hidden = matches.length > 0;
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
    for (const input of choices) if (!input.disabled) input.checked = all.checked;
    updateSelection();
  });
  form.addEventListener('change', updateSelection);
  if (!filters) {
    updateSelection();
    return;
  }

  const { type, miles, contacted, date, zone } = form.elements;
  zone.value = Intl.DateTimeFormat().resolvedOptions().timeZone;
  function localDay(iso) {
    if (!iso) return '';
    const stamp = new Date(iso);
    return [stamp.getFullYear(), stamp.getMonth() + 1, stamp.getDate()]
      .map(part => String(part).padStart(2, '0')).join('-');
  }
  const rows = choices.map(input => {
    const row = input.closest('tr');
    return { row, input, day: localDay(row.dataset.last) };
  });
  function filterRows() {
    const mode = contacted.value;
    date.disabled = !['before', 'since'].includes(mode);
    date.required = !date.disabled;
    document.getElementById('date-filter').hidden = date.disabled;
    for (const { row, input, day } of rows) {
      const distance = row.dataset.miles;
      const match = (!type.value || row.dataset.kind === type.value)
        && (!miles?.value || (distance !== '' && Number(distance) <= miles.valueAsNumber))
        && (!mode || (mode === 'never' ? !day : day &&
          (!date.value || (mode === 'before' ? day < date.value : day >= date.value))));
      input.disabled = row.hidden = !match;
      if (!match) input.checked = false;
    }
    updateSelection();
  }
  filters.addEventListener('input', filterRows);
  document.getElementById('clear-filters').addEventListener('click', () => {
    for (const field of [type, miles, contacted, date]) if (field) field.value = '';
    filterRows();
  });
  window.addEventListener('pageshow', filterRows);
  filterRows();
})();
