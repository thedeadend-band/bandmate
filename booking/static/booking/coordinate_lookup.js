document.querySelectorAll('[data-coordinate-lookup]').forEach(section => {
    const endpoint = section.dataset.coordinateLookup;
    const button = section.querySelector('[data-coordinate-start]');
    const progress = section.querySelector('[data-coordinate-progress]');
    const status = section.querySelector('[data-coordinate-status]');
    const evidence = section.querySelector('[data-coordinate-evidence]');
    const errors = {
        provider_not_configured: 'Add an OpenCage API key and daily limit in Settings.',
        address_required: 'Save an address or place before running a lookup.',
        no_coordinate_matches: 'OpenCage found no matches. Check the saved address and try again.',
        provider_daily_quota: 'The OpenCage daily lookup limit has been reached.',
        location_changed_or_suppressed: 'The saved location changed or is unavailable. Please try again.',
    };

    async function lookup(method = 'GET') {
        if (method === 'POST') showProgress();
        try {
            const response = await fetch(endpoint, {
                method,
                headers: {'X-CSRFToken': section.querySelector('[name=csrfmiddlewaretoken]').value},
                cache: 'no-store',
            });
            const data = await response.json();
            if (data.latitude != null && data.longitude != null) {
                const latitude = document.querySelector(`[name="${section.dataset.latitude}"]`);
                const longitude = document.querySelector(`[name="${section.dataset.longitude}"]`);
                if (latitude && longitude && !latitude.value && !longitude.value) {
                    latitude.value = data.latitude;
                    longitude.value = data.longitude;
                    const revision = document.querySelector('[name=revision]');
                    if (revision && revision.value === String(data.previous_revision)) revision.value = data.revision;
                    for (const field of ['geocoded_address', 'address_original']) {
                        const input = document.querySelector('[name=' + field + ']');
                        if (input && !input.value) input.value = data[field];
                    }
                    const note = document.querySelector('[name=location_evidence]');
                    if (note && !note.value) note.value = data.evidence;
                }
                status.textContent = `Coordinates saved: ${data.latitude}, ${data.longitude}`;
                evidence.textContent = data.evidence;
                evidence.hidden = !data.evidence;
                progress.hidden = true;
                button.hidden = true;
                const locationPage = section.closest('.location-page');
                if (locationPage && data.map) {
                    const panel = locationPage.querySelector('[data-street-map]');
                    panel.querySelector('iframe').src = data.map.embed;
                    panel.querySelector('[data-directions]').href = data.map.directions;
                    panel.querySelector('[data-coordinates]').textContent = data.map.coordinates;
                    panel.hidden = false;
                    section.closest('[data-unmapped]').hidden = true;
                    if (data.distance != null) {
                        locationPage.querySelector('[data-miles]').textContent = data.distance.toFixed(1);
                        locationPage.querySelector('[data-home-distance]').hidden = false;
                    }
                }
                return;
            }
            if (data.status === 'queued' || data.status === 'running') {
                showProgress();
                window.setTimeout(lookup, 1500);
                return;
            }
            stopProgress(data.status === 'failed' ? errors[data.error] || 'Coordinate lookup failed. Try again.' : '');
        } catch {
            stopProgress('Could not check the lookup status. Try again.');
        }
    }

    function showProgress() {
        button.disabled = true;
        progress.hidden = false;
        status.textContent = 'Looking up coordinates…';
    }

    function stopProgress(message) {
        button.disabled = false;
        progress.hidden = true;
        status.textContent = message;
    }

    button.addEventListener('click', () => lookup('POST'));
    lookup();
});
