// Filter the original options, leaving the select responsible for form submission.
document.querySelectorAll('[data-record-search]').forEach(search => {
    const select = document.getElementById(search.getAttribute('aria-controls'));
    if (!select) return;
    const status = search.nextElementSibling;
    select.after(status);
    const choices = Array.from(select.options, option => ({
        option, text: option.text.toLowerCase()
    }));

    function filterChoices() {
        const query = search.value.trim().toLowerCase();
        const terms = query.split(/\s+/);
        const selected = new Set(select.selectedOptions);
        const options = [];
        let matches = 0;
        let kept = 0;
        for (const {option, text} of choices) {
            if (!option.value) {
                options.push(option);
            } else if (terms.every(term => text.includes(term))) {
                options.push(option);
                matches++;
            } else if (selected.has(option)) {
                // Searching must never clear an existing link, including on multi-selects.
                options.push(option);
                kept++;
            }
        }
        select.replaceChildren(...options);
        for (const option of selected) option.selected = true;
        const result = matches ? `${matches} ${matches === 1 ? 'match' : 'matches'}.` : 'No matches.';
        status.textContent = query ? result + (kept ? ' Current selection kept.' : '') : '';
    }

    search.addEventListener('input', filterChoices);
    search.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing) {
            event.preventDefault();
            select.focus();
        }
    });
    select.addEventListener('change', () => {
        if (search.value) filterChoices();
    });
    search.hidden = false;
});
