const nextRun = document.querySelector('[data-automation-next-run]');
if (nextRun) {
    nextRun.textContent = new Date(nextRun.dateTime).toLocaleString(undefined, {
        dateStyle: 'medium', timeStyle: 'short',
    });
}

const schedule = document.querySelector('[data-automation-settings]');
if (schedule) {
    const enabled = schedule.elements.namedItem('enabled');
    const nextDue = schedule.elements.namedItem('next_due');
    const fields = ['interval_days', 'next_due', 'budget_usd'];
    schedule.elements.namedItem('browser_timezone').value = Intl.DateTimeFormat().resolvedOptions().timeZone || '';

    function localMinute(date) {
        return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }

    function updateMinimum() {
        const nextMinute = (Math.floor(Date.now() / 60000) + 1) * 60000;
        nextDue.min = localMinute(new Date(nextMinute));
    }

    if (nextDue.dataset.scheduledTime) {
        nextDue.value = localMinute(new Date(nextDue.dataset.scheduledTime));
    }

    function updateScheduleFields() {
        for (const name of fields) {
            schedule.elements.namedItem(name).disabled = !enabled.checked;
        }
        updateMinimum();
    }
    enabled.addEventListener('change', updateScheduleFields);
    nextDue.addEventListener('focus', updateMinimum);
    updateScheduleFields();
}
