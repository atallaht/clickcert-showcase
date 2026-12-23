// Private original-PDF reader. The authenticated download remains the fallback.
(function () {
  'use strict';
  const reader = document.getElementById('source-reader');
  if (!reader || !reader.showModal) return;
  const el = id => document.getElementById('source-' + id);
  const canvas = el('canvas');
  const viewport = el('viewport');
  const status = el('status');
  const pageInput = el('page');
  const assets = new URL(reader.dataset.pdfjsBase, location.href);
  let library, pdf, loadingTask, renderTask, trigger, previousOverflow;
  let session = 0, rendering = 0, number = 1, zoom = 1, failures = 0;

  const compact = matchMedia('(max-width: 600px), (max-width: 960px) and (max-height: 500px)');
  const toolbar = reader.querySelector('.source-toolbar');
  const heading = reader.querySelector('.source-heading');
  function errorMessage(reload) {
    const recovery = reload ? 'Reload the page and reopen this source' : 'Try again';
    el('error').textContent = `This source ${reload ? 'still ' : ''}could not be loaded. ${recovery}${compact.matches ? '' : (reload ? ', or download the original' : ' or download the original')}. If your session expired, sign in again.`;
  }
  function layout() {
    // Keep DOM/tab order aligned with the visual layout; never clone controls.
    const focused = document.activeElement;
    if (compact.matches) {
      toolbar.append(el('close'));
      reader.append(toolbar);
    } else {
      heading.append(el('close'));
      reader.insertBefore(toolbar, status);
    }
    if (!el('error').hidden) errorMessage(failures > 1);
    if (reader.open && reader.contains(focused)) {
      (focused.getClientRects().length ? focused : el('close')).focus({preventScroll: true});
    } else if (reader.open && !reader.contains(document.activeElement)) {
      // A breakpoint crossing can drop focus from a control hidden by the new
      // media state before this handler runs, stranding it outside the modal
      // dialog; the race reaches handlers in different orders across engines.
      // The dialog is modal, so reclaim any escaped focus to Close.
      el('close').focus({preventScroll: true});
    }
  }
  compact.addEventListener('change', layout);
  layout();

  function controls() {
    for (const [control, disabled] of [
      [pageInput, !pdf], [el('previous'), !pdf || number <= 1],
      [el('next'), !pdf || number >= pdf.numPages],
      [el('zoom-in'), !pdf || zoom >= 3], [el('zoom-out'), !pdf || zoom <= .5],
      [el('fit'), !pdf],
    ]) {
      // Disabling the active button sends native-dialog focus to BODY.
      if (disabled && document.activeElement === control) el('close').focus({preventScroll: true});
      control.disabled = disabled;
    }
    pageInput.value = number;
    el('page-total').textContent = pdf ? `of ${pdf.numPages}` : '';
  }

  async function render() {
    const current = ++rendering;
    const document = pdf;
    const previous = renderTask;
    if (previous) {
      previous.cancel();
      await previous.promise.catch(() => {});
    }
    if (!document || current !== rendering || !reader.open) return;
    viewport.setAttribute('aria-busy', 'true');
    const page = await document.getPage(number);
    if (current !== rendering) return;
    const scale = (viewport.clientWidth - 32) / page.getViewport({scale: 1}).width * zoom;
    const view = page.getViewport({scale});
    // Bound backing-store memory on high-DPR screens and large source pages.
    const ratio = Math.min(devicePixelRatio || 1, 2, Math.sqrt(16000000 / (view.width * view.height)));
    canvas.width = Math.floor(view.width * ratio);
    canvas.height = Math.floor(view.height * ratio);
    canvas.style.width = view.width + 'px';
    canvas.style.height = view.height + 'px';
    const task = renderTask = page.render({canvasContext: canvas.getContext('2d'), viewport: view,
      transform: [ratio, 0, 0, ratio, 0, 0]});
    try { await task.promise; }
    catch (error) { if (current !== rendering) return; throw error; }
    if (current !== rendering) return;
    renderTask = null;
    failures = 0;
    canvas.hidden = false;
    canvas.setAttribute('aria-label', `Original PDF page ${number} of ${document.numPages}`);
    viewport.setAttribute('aria-busy', 'false');
    el('zoom').textContent = Math.round(scale * 100) + '%';
    status.textContent = `PDF page ${number} of ${document.numPages}`;
    controls();
  }

  function releaseDocument() {
    ++rendering;
    if (renderTask) { renderTask.cancel(); renderTask = null; }
    if (loadingTask) { loadingTask.destroy().catch(() => {}); loadingTask = null; }
    pdf = null;
    canvas.hidden = true;
    canvas.width = canvas.height = 0;
  }

  function showError(current) {
    if (current !== session || !reader.open) return;
    el('close').focus({preventScroll: true});
    releaseDocument();
    controls();
    status.textContent = '';
    // A failed module/worker can stay cached for this document. After one
    // unsuccessful retry (or reopen), offer an honest full-page recovery.
    const reload = ++failures > 1;
    errorMessage(reload);
    el('retry').textContent = reload ? 'Reload page' : 'Try again';
    el('error').hidden = false;
    el('retry').hidden = false;
    viewport.setAttribute('aria-busy', 'false');
  }

  function close() {
    ++session;
    releaseDocument();
    reader.close();
    reader.hidden = true;
    document.body.style.overflow = previousOverflow;
    if (trigger && trigger.isConnected) trigger.focus({preventScroll: true});
  }

  el('close').addEventListener('click', close);
  reader.addEventListener('cancel', event => { event.preventDefault(); close(); });
  reader.addEventListener('click', event => {
    const rect = reader.getBoundingClientRect();
    if (event.target === reader && (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom)) close();
  });
  reader.addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const focusable = [...reader.querySelectorAll('button:not(:disabled), input:not(:disabled), a[href], [tabindex="0"]')]
      .filter(control => control.getClientRects().length && getComputedStyle(control).visibility !== 'hidden');
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  function redraw() {
    const current = session;
    render().catch(() => showError(current));
  }

  let viewportWidth = 0;
  new ResizeObserver(() => {
    const width = viewport.clientWidth;
    if (width === viewportWidth) return;
    viewportWidth = width;
    if (pdf && reader.open) redraw();
  }).observe(viewport);

  function go(value) {
    if (!pdf) return;
    if (!Number.isInteger(value) || value < 1 || value > pdf.numPages) {
      pageInput.value = number;
      status.textContent = `Enter a PDF page from 1 to ${pdf.numPages}.`;
      return;
    }
    number = value;
    viewport.scrollTop = viewport.scrollLeft = 0;
    controls();
    redraw();
  }
  el('previous').addEventListener('click', () => go(number - 1));
  el('next').addEventListener('click', () => go(number + 1));
  pageInput.addEventListener('change', () => go(Number(pageInput.value)));
  pageInput.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); go(Number(pageInput.value)); }
  });
  for (const [id, factor] of [['zoom-in', 1.25], ['zoom-out', .8], ['fit', 0]]) {
    el(id).addEventListener('click', () => {
      zoom = factor ? Math.min(3, Math.max(.5, zoom * factor)) : 1;
      controls();
      redraw();
    });
  }

  async function load() {
    const current = ++session;
    releaseDocument();
    const link = trigger;
    number = Number(link.dataset.pdfPage) || 1;
    zoom = 1;
    // Retry is about to disappear; never leave focus on a hidden control.
    el('close').focus({preventScroll: true});
    el('location').textContent = '';
    el('zoom').textContent = '';
    el('error').hidden = el('retry').hidden = true;
    status.textContent = 'Loading original PDF…';
    viewport.scrollTop = viewport.scrollLeft = 0;
    viewport.setAttribute('aria-busy', 'true');
    controls();
    try {
      library = library || import(new URL('pdf.min.mjs', assets).href);
      const pdfjs = await library;
      if (current !== session) return;
      pdfjs.GlobalWorkerOptions.workerSrc = new URL('pdf.worker.min.mjs', assets).href;
      loadingTask = pdfjs.getDocument({
        url: link.href, withCredentials: true, isEvalSupported: false,
        cMapUrl: new URL('cmaps/', assets).href, cMapPacked: true,
        standardFontDataUrl: new URL('standard_fonts/', assets).href,
        wasmUrl: new URL('wasm/', assets).href,
      });
      const loadedPdf = await loadingTask.promise;
      if (current !== session) return;
      pdf = loadedPdf;
      const citedPage = Number(link.dataset.pdfPage);
      if (!Number.isSafeInteger(citedPage) || citedPage < 1) {
        number = 1;
        el('location').textContent = 'No exact PDF page is provided. Opened PDF page 1; use the citation to locate the passage.';
      } else if (citedPage > pdf.numPages) {
        number = 1;
        el('location').textContent = `Cited PDF page ${citedPage} is unavailable in this file. Opened PDF page 1.`;
      } else {
        number = citedPage;
        el('location').textContent = 'Opened the cited PDF page. Controls use PDF page numbers, not printed labels.';
      }
      pageInput.max = pdf.numPages;
      controls();
      await render();
    } catch (error) {
      showError(current);
    }
  }
  el('retry').addEventListener('click', () => {
    if (failures > 1) location.reload();
    else load();
  });
  document.addEventListener('click', function (event) {
    const link = event.target.closest('a.source-dl');
    if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    trigger = link;
    el('citation').textContent = link.dataset.sourceCitation;
    el('download').href = link.href;
    el('download').download = link.download;
    previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    reader.hidden = false;
    reader.showModal();
    el('close').focus({preventScroll: true});
    load();
  });
})();
