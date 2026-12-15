(() => {
    const timestamps = document.querySelectorAll('time[data-local-time]');
    if (!timestamps.length) return;

    const formatter = new Intl.DateTimeFormat(undefined, {
        year: 'numeric', month: 'short', day: 'numeric',
        hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    });
    const dateOnly = new Intl.DateTimeFormat(undefined, {year: 'numeric', month: 'short', day: 'numeric'});
    for (const timestamp of timestamps) {
        const instant = new Date(timestamp.dateTime);
        if (!Number.isFinite(instant.getTime())) continue;
        const fullTime = formatter.format(instant);
        if (timestamp.hasAttribute('data-date-only')) {
            timestamp.textContent = dateOnly.format(instant);
            timestamp.title = fullTime;
        } else timestamp.textContent = fullTime;
    }
})();
