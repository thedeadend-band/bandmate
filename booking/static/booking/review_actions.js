const reviewTables = document.querySelector('[data-review-tables]');
let reviewInProgress = false;

reviewTables.addEventListener('submit', async event => {
    const form = event.target;
    const action = event.submitter?.value;
    if (!form.matches('[data-review-form]') || !action) return;

    event.preventDefault();
    if (reviewInProgress) return;

    const row = form.closest('tr');
    const status = row.querySelector('[data-review-status]');
    const details = row.querySelector('[data-review-details]');
    const buttons = reviewTables.querySelectorAll('[data-review-action]');
    const body = new FormData(form);
    body.set('action', action);

    reviewInProgress = true;
    buttons.forEach(button => { button.disabled = true; });
    details.hidden = true;
    status.textContent = action === 'accept' ? 'Saving suggestion and linked records…' : 'Rejecting suggestion…';

    try {
        // The submit buttons named "action" can mask the form's action property.
        const response = await fetch(form.getAttribute('action'), {
            method: 'POST',
            headers: {Accept: 'application/json'},
            body,
        });
        const result = await response.json();
        const expectedStatus = action === 'accept' ? 'accepted' : 'rejected';
        if (!response.ok || result.status !== expectedStatus) {
            throw new Error(result.error || 'The review action could not be completed.');
        }

        window.location.reload();
    } catch (error) {
        status.textContent = error instanceof SyntaxError || error instanceof TypeError
            ? 'The review action could not be completed. Open the suggestion to check its status.'
            : error.message;
        details.hidden = false;
        buttons.forEach(button => { button.disabled = false; });
        reviewInProgress = false;
    }
});
