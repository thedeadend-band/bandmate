document.querySelectorAll('[data-contact-picker]').forEach(picker => {
    const search = picker.querySelector('input');
    const select = picker.querySelector('select');
    const status = picker.querySelector('[role="status"]');
    const contacts = Array.from(select.options, option => ({
        option, text: option.text.toLowerCase()
    }));

    function filterContacts() {
        const query = search.value.trim().toLowerCase();
        const selected = select.value;
        let matches = 0;
        let keptSelection = false;
        const options = [];
        for (const {option, text} of contacts) {
            if (!option.value) {
                options.push(option);
            } else if (text.includes(query)) {
                options.push(option);
                matches++;
            } else if (option.value === selected) {
                // Typing a search must never unassign the saved contact.
                options.push(option);
                keptSelection = true;
            }
        }
        select.replaceChildren(...options);
        select.value = selected;
        const result = matches ? `${matches} ${matches === 1 ? 'match' : 'matches'}.` : 'No matches.';
        status.textContent = query ? result + (keptSelection ? ' Current selection kept.' : '') : '';
    }

    search.addEventListener('input', filterContacts);
    search.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing) {
            event.preventDefault();
            select.focus();
        }
    });
    select.addEventListener('change', filterContacts);
    search.hidden = false;
});
