(() => {
  const edit = document.getElementById('directory-edit');
  const form = document.getElementById('directory-selection');
  if (!edit || !form) return;

  const page = form.querySelector('[data-select-page]');
  const rows = Array.from(form.querySelectorAll('[name="selected"]'));
  const actions = form.querySelector('.directory-actions');
  const count = actions.querySelector('[data-selection-count]');

  function updateSelection() {
    const total = rows.filter(box => box.checked).length;
    page.checked = total === rows.length;
    page.indeterminate = total > 0 && !page.checked;
    count.textContent = total + ' of ' + rows.length + ' selected on this page';
    actions.querySelectorAll('[type="submit"]').forEach(button => {
      button.disabled = total === 0;
    });
  }

  function setEditing(editing) {
    edit.setAttribute('aria-pressed', String(editing));
    edit.textContent = editing ? 'Cancel' : 'Edit';
    actions.hidden = !editing;
    form.querySelectorAll('.directory-check').forEach(cell => { cell.hidden = !editing; });
    form.reset();
    updateSelection();
    if (editing) {
      form.querySelector('.feature-table-scroll').scrollLeft = 0;
      document.getElementById('booking-records').scrollIntoView({block: 'start'});
      page.focus({preventScroll: true});
    }
  }

  edit.addEventListener('click', () => setEditing(actions.hidden));
  actions.querySelector('[data-cancel]').addEventListener('click', () => {
    setEditing(false);
    edit.focus();
  });
  form.addEventListener('change', event => {
    if (event.target === page) rows.forEach(box => { box.checked = page.checked; });
    updateSelection();
  });
  // Keep large selections below Django's form field count limit.
  form.addEventListener('formdata', event => {
    const selected = event.formData.getAll('selected');
    if (selected.length > 100) event.formData.set('selected', selected.join(','));
  });
  window.addEventListener('pageshow', () => {
    if (!actions.hidden) updateSelection();
  });
  edit.hidden = false;
})();
