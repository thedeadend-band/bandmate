(() => {
  const form = document.querySelector('.gmail-sync');
  if (!form) return;
  const button = form.querySelector('button');
  const spinner = form.querySelector('.booking-test-spinner');
  const progress = form.querySelector('progress');
  const label = form.querySelector('[data-sync-label]');
  const last = form.querySelector('[data-last-sync]');
  const error = form.querySelector('[data-sync-error]');
  const formatter = new Intl.DateTimeFormat(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
  });
  let timer;
  let busy = button.disabled;
  let pending = null;
  let stopped = false;

  function showProgress(active, completed = 0, total = 0) {
    busy = button.disabled = active;
    spinner.hidden = progress.hidden = !active;
    if (total) {
      progress.max = total;
      progress.value = completed;
    } else {
      progress.removeAttribute('value');
    }
  }

  function schedule() {
    clearTimeout(timer);
    if (!stopped && !document.hidden) timer = setTimeout(refresh, busy ? 3000 : 30000);
  }

  async function refresh(submit = false) {
    if (stopped || (pending && !submit)) return;
    clearTimeout(timer);
    if (submit) {
      showProgress(true);
      label.textContent = 'Requesting sync…';
    }
    const request = new AbortController();
    // An idle poll must never overwrite a newer manual request.
    if (pending) pending.abort();
    pending = request;
    const timeout = setTimeout(() => request.abort(), 15000);
    try {
      const response = await fetch(form.action, {
        method: submit ? 'POST' : 'GET', body: submit ? new FormData(form) : undefined,
        headers: {Accept: 'application/json'}, cache: 'no-store', signal: request.signal,
      });
      if (pending !== request) return;
      if (response.redirected || [400, 403, 404].includes(response.status)) {
        stopped = true;
        showProgress(false);
        button.disabled = true;
        label.textContent = 'Gmail sync unavailable. Reload this page to check your connection and access.';
        error.hidden = true;
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (pending !== request) return;
      error.hidden = true;
      form.dataset.state = data.state;
      label.textContent = data.label;
      showProgress(data.busy, data.completed, data.total);
      const previous = last.querySelector('time')?.dateTime;
      if (data.synced_at && Date.parse(data.synced_at) !== Date.parse(previous)) {
        const time = document.createElement('time');
        time.dateTime = data.synced_at;
        time.textContent = formatter.format(new Date(data.synced_at));
        last.replaceChildren(time);
      }
    } catch {
      if (pending !== request) return;
      error.textContent = 'Could not check sync status. Retrying automatically.';
      error.hidden = false;
    } finally {
      clearTimeout(timeout);
      if (pending === request) {
        pending = null;
        schedule();
      }
    }
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!busy) refresh(true);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else refresh();
  });
  schedule();
})();
