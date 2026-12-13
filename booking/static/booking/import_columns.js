const columnForm = document.querySelector('[data-column-form]');
const controls = columnForm.querySelector('[data-column-controls]');
if (controls) controls.hidden = false;
controls?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-select]');
    if (!button) return;
    for (const column of columnForm.querySelectorAll('input[name="columns"]')) {
        column.checked = button.dataset.select === 'all';
    }
});

const submitButton = columnForm.querySelector('button[type="submit"]');
const progress = columnForm.querySelector('[data-import-progress]');
columnForm.addEventListener('submit', (event) => {
    if (submitButton.disabled) return event.preventDefault();
    submitButton.disabled = true;
    progress.hidden = false;
});
window.addEventListener('pageshow', () => {
    submitButton.disabled = false;
    progress.hidden = true;
});
