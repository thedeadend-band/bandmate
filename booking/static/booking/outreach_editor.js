(() => {
  const field = document.querySelector('textarea[data-rich-body]');
  if (!field || !document.execCommand) return;
  const form = field.form;
  const format = form.elements.is_html;
  const isTemplate = field.dataset.richBody === 'template';
  const fragment = document.querySelector('#outreach-editor').content.cloneNode(true);
  const editor = fragment.querySelector('.email-editor');
  const copy = editor.querySelector('.email-copy');
  const toolbar = editor.querySelector('.email-toolbar');
  const links = editor.querySelector('.email-link');
  const destination = links.querySelector('input');
  const placeholders = fragment.querySelector('select');
  const allowed = new Set('P DIV BR STRONG B EM I U S STRIKE H2 H3 BLOCKQUOTE UL OL LI A'.split(' '));
  const blocked = new Set('SCRIPT STYLE OBJECT SVG MATH IFRAME TEMPLATE'.split(' '));
  let range;
  let source = false;

  function validLink(value) {
    if (isTemplate && /^{{\s*(epk_url|band_website)\s*}}$/.test(value)) return true;
    if (!/^(https?:\/\/|mailto:|tel:)[^\s<>"{}]+$/i.test(value)) return false;
    try { new URL(value); return true; } catch { return false; }
  }

  // Parse pasted or typed markup in an inert template. Only recreate supported
  // elements in the live document. The server independently sanitizes all HTML.
  function cleaned(html) {
    const inert = document.createElement('template');
    inert.innerHTML = html;
    function append(parent, node) {
      if (node.nodeType === Node.TEXT_NODE) {
        parent.append(node.data);
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE || blocked.has(node.tagName)) return;
      if (allowed.has(node.tagName)) {
        const child = document.createElement(node.tagName);
        const href = node.getAttribute('href');
        if (node.tagName === 'A' && href && validLink(href)) child.setAttribute('href', href);
        parent.append(child);
        parent = child;
      }
      node.childNodes.forEach(item => append(parent, item));
    }
    const container = document.createElement('div');
    inert.content.childNodes.forEach(node => append(container, node));
    return container;
  }

  function plain(text) {
    const container = document.createElement('div');
    if (!text) return container;
    text.split(/\n\n/).forEach(paragraph => {
      const p = document.createElement('p');
      paragraph.split('\n').forEach((line, i) => {
        if (i) p.append(document.createElement('br'));
        p.append(line);
      });
      container.append(p);
    });
    return container;
  }

  function sync() {
    field.value = cleaned(source ? field.value : copy.innerHTML).innerHTML;
    format.value = 'True';
  }

  function remember() {
    const selection = window.getSelection();
    if (selection.rangeCount && copy.contains(selection.getRangeAt(0).commonAncestorContainer)) {
      range = selection.getRangeAt(0).cloneRange();
    }
  }

  function restore() {
    if (document.activeElement === copy) {
      remember();
      return;
    }
    copy.focus();
    if (range && copy.contains(range.commonAncestorContainer)) {
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
    }
  }

  function activeLink() {
    if (!range) return null;
    const node = range.startContainer;
    const element = node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
    return element?.closest('a');
  }

  function updateButtons() {
    for (const button of toolbar.querySelectorAll('button')) {
      const cmd = button.dataset.command;
      if (cmd === 'source' || cmd === 'removeFormat') continue;
      const pressed = cmd === 'link' ? !!activeLink() :
        cmd === 'heading' ? document.queryCommandValue('formatBlock') === 'h2' : document.queryCommandState(cmd);
      button.setAttribute('aria-pressed', String(pressed));
    }
  }

  function execute(cmd, value) {
    restore();
    document.execCommand('styleWithCSS', false, false);
    document.execCommand(cmd, false, value);
    remember();
    sync();
    updateButtons();
  }

  function toggleSource() {
    if (!source) sync();
    else {
      const clean = cleaned(field.value);
      copy.replaceChildren(...clean.childNodes);
      range = null;
    }
    source = !source;
    copy.hidden = source;
    field.hidden = !source;
    for (const button of toolbar.querySelectorAll('button')) {
      if (button.dataset.command === 'source') button.setAttribute('aria-pressed', String(source));
      else button.disabled = source;
    }
    (source ? field : copy).focus();
  }

  function showLink() {
    restore();
    remember();
    const anchor = activeLink();
    links.hidden = false;
    links.querySelector('[data-unlink]').hidden = !anchor;
    destination.value = anchor?.getAttribute('href') || '';
    destination.focus();
    destination.select();
    if (anchor) range.selectNodeContents(anchor);
  }

  function closeLink() {
    destination.setCustomValidity('');
    links.hidden = true;
    restore();
  }

  function applyLink() {
    const url = destination.value.trim();
    if (!validLink(url)) {
      destination.setCustomValidity('Enter an https://, http://, mailto: or tel: link.');
      destination.reportValidity();
      return;
    }
    closeLink();
    if (range && !range.collapsed) execute('createLink', url);
    else {
      const a = document.createElement('a');
      a.setAttribute('href', url);
      a.textContent = url;
      execute('insertHTML', a.outerHTML);
    }
  }

  const initial = format.value.toLowerCase() === 'true' ? cleaned(field.value) : plain(field.value);
  copy.replaceChildren(...initial.childNodes);
  field.before(fragment);
  editor.append(field);
  field.hidden = true;
  field.required = false;
  form.querySelector('label[for="' + field.id + '"]').addEventListener('click', event => {
    if (!source) { event.preventDefault(); copy.focus(); }
  });
  document.addEventListener('selectionchange', () => {
    if (document.activeElement === copy) { remember(); updateButtons(); }
  });
  copy.addEventListener('focus', () => document.execCommand('defaultParagraphSeparator', false, 'p'));
  copy.addEventListener('input', () => { remember(); sync(); });
  copy.addEventListener('blur', remember);
  copy.addEventListener('drop', event => event.preventDefault());
  copy.addEventListener('paste', event => {
    event.preventDefault();
    remember();
    const html = event.clipboardData.getData('text/html');
    if (html) execute('insertHTML', cleaned(html).innerHTML);
    else execute('insertText', event.clipboardData.getData('text/plain'));
  });
  copy.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      showLink();
    }
  });
  toolbar.addEventListener('mousedown', event => { remember(); event.preventDefault(); });
  toolbar.addEventListener('click', event => {
    const cmd = event.target.closest('button')?.dataset.command;
    if (!cmd) return;
    if (!links.hidden) closeLink();
    if (cmd === 'source') toggleSource();
    else if (cmd === 'link') showLink();
    else if (cmd === 'heading') execute('formatBlock', document.queryCommandValue('formatBlock') === 'h2' ? 'p' : 'h2');
    else {
      if (cmd === 'removeFormat') execute('unlink');
      execute(cmd);
    }
  });
  links.querySelector('[data-apply]').addEventListener('click', applyLink);
  links.querySelector('[data-cancel]').addEventListener('click', closeLink);
  links.querySelector('[data-unlink]').addEventListener('click', () => { closeLink(); execute('unlink'); });
  links.querySelectorAll('[data-link-placeholder]').forEach(button => {
    button.addEventListener('click', () => {
      destination.value = '{{' + button.dataset.linkPlaceholder + '}}';
      applyLink();
    });
  });
  destination.addEventListener('input', () => destination.setCustomValidity(''));
  destination.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); applyLink(); }
    if (event.key === 'Escape') closeLink();
  });
  placeholders?.addEventListener('change', () => {
    if (!placeholders.value) return;
    const value = '{{' + placeholders.value + '}}';
    if (source) {
      field.setRangeText(value, field.selectionStart, field.selectionEnd, 'end');
      field.focus();
    } else execute('insertText', value);
    placeholders.value = '';
  });
  form.addEventListener('submit', () => {
    if (format.value.toLowerCase() === 'true') sync();
  });
})();
