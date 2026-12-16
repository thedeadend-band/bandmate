(() => {
  const form = document.querySelector('#manual-outreach .manual-entry');
  if (!form) return;
  const date = form.elements.contacted_on;
  form.elements.zone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  const today = new Date();
  date.max = [today.getFullYear(), today.getMonth() + 1, today.getDate()]
    .map(value => String(value).padStart(2, '0')).join('-');
  if (!date.value) date.value = date.max;
})();
