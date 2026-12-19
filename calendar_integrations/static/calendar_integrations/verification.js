(() => {
  // Only a manager's form submission runs a Google permission check. Polling
  // reads BandMate's saved status and leaves the other forms on the page alone.
  const pending = '[data-calendar-status][data-check-pending]';
  const formatter = new Intl.DateTimeFormat(undefined, {
    year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short'
  });

  async function readPage(url, options = {}) {
    const response = await fetch(url, {cache: 'no-store', mode: 'same-origin', ...options});
    if (!response.ok) throw new Error('Calendar status unavailable');
    return new DOMParser().parseFromString(await response.text(), 'text/html');
  }

  function update(panel, page) {
    const result = page.getElementById(panel.id);
    if (!result?.hasAttribute('data-calendar-status')) throw new Error('Calendar status unavailable');
    for (const time of result.querySelectorAll('time[data-local-time]')) {
      time.textContent = formatter.format(new Date(time.dateTime));
    }
    if (panel.textContent !== result.textContent || panel.hasAttribute('aria-busy')) {
      panel.replaceWith(result);
    }
  }

  function showError(panel) {
    if (panel.querySelector('[role="alert"]')) return;
    const message = document.createElement('p');
    message.setAttribute('role', 'alert');
    message.textContent = 'Unable to refresh calendar permissions. Reload this page to check the latest status.';
    panel.append(message);
  }

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('[data-check-now]')) return;
    event.preventDefault();
    const panel = form.closest('[data-calendar-status]');
    if (panel.hasAttribute('aria-busy')) return;
    const button = form.querySelector('button');
    const label = button.textContent;
    panel.setAttribute('aria-busy', 'true');
    button.disabled = true;
    button.innerHTML = '<span class="wiz-spinner" aria-hidden="true"></span> Verifying…';
    try {
      update(panel, await readPage(form.action, {method: 'POST', body: new FormData(form)}));
    } catch {
      showError(panel);
    } finally {
      panel.removeAttribute('aria-busy');
      button.disabled = false;
      button.textContent = label;
    }
  });

  async function refresh() {
    const panels = Array.from(document.querySelectorAll(pending));
    if (!panels.length || document.hidden) return;
    try {
      const page = await readPage(location.href);
      for (const panel of panels) {
        if (panel.isConnected && !panel.hasAttribute('aria-busy')) update(panel, page);
      }
    } catch {
      panels.forEach(showError);
    }
  }
  async function poll() {
    await refresh();
    setTimeout(poll, 15000);
  }
  setTimeout(poll, 15000);
})();
