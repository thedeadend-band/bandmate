(() => {
    const timestamps = document.querySelectorAll('time[data-local-time]');
    if (!timestamps.length) return;

    const formatter = new Intl.DateTimeFormat(undefined, {
        year: 'numeric', month: 'short', day: 'numeric',
        hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    });
    for (const timestamp of timestamps) {
        const instant = new Date(timestamp.dateTime);
        if (Number.isFinite(instant.getTime())) timestamp.textContent = formatter.format(instant);
    }
})();
