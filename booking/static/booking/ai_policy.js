for (const form of document.querySelectorAll('[data-ai-policy]')) {
  const enabled = form.elements.ai_enabled;
  const fields = form.querySelector('fieldset');
  const select = form.elements.ai_model;
  const quote = form.elements.pricing_quote;
  const rate = form.querySelector('[data-model-rate]');
  const save = form.querySelector('button[type="submit"]');
  let pricingRequest;
  let keyValid = fields.dataset.keyValid === 'true';
  function updateFields() {
    enabled.disabled = !keyValid;
    fields.disabled = !keyValid || !enabled.checked;
    save.disabled = keyValid && enabled.checked && Boolean(pricingRequest);
  }
  async function loadPricing() {
    pricingRequest?.abort();
    pricingRequest = null;
    quote.value = '';
    rate.hidden = !keyValid || !select.value;
    if (rate.hidden) {
      updateFields();
      return;
    }
    const request = new AbortController();
    pricingRequest = request;
    updateFields();
    rate.textContent = 'Looking up model pricing…';
    const url = new URL(form.dataset.pricingUrl, document.baseURI);
    url.searchParams.set('model', select.value);
    try {
      const response = await fetch(url, {signal: request.signal, cache: 'no-store'});
      if (!response.ok) throw new Error('Pricing unavailable');
      const data = await response.json();
      if (pricingRequest !== request) return;
      if (data.rates) {
        const source = data.quote ? 'OpenAI standard pricing' : 'Saved pricing';
        rate.textContent = `${source} · $${data.rates.input} input / $${data.rates.output} output per million tokens`;
        quote.value = data.quote;
      } else {
        rate.textContent = 'Published rates are unavailable. You can enter them under OpenAI model allowlist and pricing.';
      }
    } catch {
      if (pricingRequest === request) rate.textContent = 'Could not load pricing. Select the model again to retry.';
    } finally {
      if (pricingRequest === request) {
        pricingRequest = null;
        updateFields();
      }
    }
  }
  select.addEventListener('change', loadPricing);
  enabled.addEventListener('change', updateFields);
  document.addEventListener('booking:openai-checked', ({detail}) => {
    keyValid = detail.key_validated;
    document.querySelector('[data-integration-verified="openai"]').hidden = !keyValid;
    const current = select.value;
    select.replaceChildren(new Option('Choose a model', ''));
    for (const model of detail.models) select.add(new Option(model, model));
    if (detail.models.includes(current)) select.value = current;
    const hint = document.querySelector('[data-ai-hint]');
    hint.hidden = keyValid && detail.models.length > 0;
    hint.textContent = keyValid
      ? 'Run Test key connection to load models available to this key.'
      : 'Save and validate an API key to enable AI and edit its limits.';
    loadPricing();
  });
  loadPricing();
}

const check = document.querySelector('[data-openai-check]');
if (check) {
  const button = check.querySelector('button[type="submit"]');
  const spinner = document.querySelector('.booking-test-spinner');
  const result = document.querySelector('[data-openai-result]');
  let startedAt;
  let statusUrl = check.dataset.statusUrl;
  let running = false;

  function display(message, busy) {
    result.textContent = message;
    spinner.hidden = !busy;
    button.disabled = busy;
  }

  async function request(url, options = {}) {
    const response = await fetch(url, {
      ...options, headers: {Accept: 'application/json'}, cache: 'no-store',
    });
    if (!response.ok || !response.headers.get('Content-Type')?.includes('application/json')) {
      throw new Error('Status unavailable');
    }
    return response.json();
  }

  function update(data) {
    check.elements.operation_key.value = data.next_operation_key;
    statusUrl = data.url;
    if (data.status === 'pending' || data.status === 'processing') {
      let message = 'Checking the OpenAI key…';
      if (data.status === 'pending') {
        if (data.attempts) message = 'OpenAI check will retry shortly…';
        else if (Date.now() - startedAt > 12000) message = 'Still queued. Check that the Booking worker is running.';
        else message = 'Waiting for the Booking worker…';
      }
      display(message, true);
      window.setTimeout(poll, 1500);
      return;
    }
    statusUrl = null;
    running = false;
    const status = data.status === 'succeeded' ? 'OpenAI key validated.'
      : data.status === 'cancelled' ? 'OpenAI key test cancelled.'
      : data.error === 'no_openai_models' ? 'OpenAI returned no models for this key.'
      : `OpenAI key test failed${data.error ? ' (' + data.error + ')' : ''}.`;
    display(status, false);
    document.dispatchEvent(new CustomEvent('booking:openai-checked', {detail: data}));
  }

  function unavailable() {
    running = false;
    display('Could not read the test status. Click Test key connection to resume.', false);
  }

  async function poll() {
    try {
      update(await request(statusUrl));
    } catch {
      unavailable();
    }
  }

  check.addEventListener('submit', async event => {
    event.preventDefault();
    if (running) return;
    running = true;
    startedAt = Date.now();
    display('Starting OpenAI key test…', true);
    if (statusUrl) {
      await poll();
      return;
    }
    try {
      update(await request(check.action, {method: 'POST', body: new FormData(check)}));
    } catch {
      unavailable();
    }
  });

  if (statusUrl) {
    startedAt = Date.now();
    running = true;
    poll();
  }
}
