const venue = document.querySelector('[name="venue"]');
const display = document.querySelector('[data-opportunity-contact]');
const contacts = JSON.parse(document.getElementById('booking-location-contacts').textContent);

function showContact() {
    display.textContent = '';
    const contact = contacts[venue.value];
    if (!contact) {
        display.textContent = venue.value ? 'Assign a booking contact to this location before saving.' : 'Choose a location to see its booking contact.';
        return;
    }
    if (!contact.url) {
        display.textContent = 'Booking contact · ' + contact.name;
        return;
    }
    const link = document.createElement('a');
    link.href = contact.url;
    link.textContent = contact.name;
    display.append('Booking contact · ', link);
}

venue.addEventListener('change', showContact);
showContact();

const stage = document.querySelector('[name="stage"]');
const gigOptions = document.querySelector('[data-confirm-gig-options]');
if (stage && gigOptions) {
    function showGigOptions() {
        const confirming = stage.value === 'confirmed';
        gigOptions.hidden = !confirming;
        gigOptions.disabled = !confirming;
    }
    stage.addEventListener('change', showGigOptions);
    showGigOptions();
}
