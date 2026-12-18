// Tables with editable rows page in place so form state survives navigation.
document.querySelectorAll('[data-client-pagination]').forEach(controls => {
  const scroll = controls.previousElementSibling;
  const body = scroll.querySelector('tbody');
  const size = controls.querySelector('select');
  const previous = controls.querySelector('[data-previous]');
  const next = controls.querySelector('[data-next]');
  const number = controls.querySelector('[data-page-number]');
  let page = 1;

  function render(target) {
    const rows = Array.from(body.rows).filter(row => !row.hasAttribute('data-filtered'));
    const limit = size.value === 'all' ? Math.max(rows.length, 1) : Number(size.value);
    const pages = Math.max(Math.ceil(rows.length / limit), 1);
    page = Math.min(pages, Math.max(1, target));
    const start = (page - 1) * limit;
    rows.forEach((row, index) => { row.hidden = index < start || index >= start + limit; });
    scroll.scrollTop = 0;
    previous.disabled = page === 1;
    next.disabled = page === pages;
    number.textContent = 'Page ' + page + ' of ' + pages;
    controls.hidden = !rows.length;
    controls.dispatchEvent(new Event('tablepagechange'));
  }

  size.addEventListener('change', () => render(1));
  previous.addEventListener('click', () => render(page - 1));
  next.addEventListener('click', () => render(page + 1));
  controls.addEventListener('rowschanged', () => render(1));
  render(1);
});
