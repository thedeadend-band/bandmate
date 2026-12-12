const columnForm = document.querySelector('[data-column-form]');
const controls = columnForm.querySelector('[data-column-controls]');
controls.hidden = false;
controls.addEventListener('click', (event) => {
    const button = event.target.closest('[data-select]');
    if (!button) return;
    for (const column of columnForm.querySelectorAll('input[name="columns"]')) {
        column.checked = button.dataset.select === 'all';
    }
});
