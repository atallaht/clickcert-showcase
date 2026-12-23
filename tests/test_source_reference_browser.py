"""PDF.js end-to-end checks use ORIGINAL synthetic PDF bytes, never study sources."""
import json
import os
from pathlib import Path
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.serving import make_server

from test_app import _mk_app, _signup_paid


PDF_NAME = 'bbs-laws-regulations.pdf'


def synthetic_pdf():
    """Three deliberately different pages, with real text and vector paint."""
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [4 0 R 6 0 R 8 0 R] /Count 3 >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    for n, color in enumerate(['0.2 0.3 0.8', '0.7 0.2 0.3', '0.2 0.6 0.3'], 1):
        content = (f'{color} rg 40 540 420 80 re f\n'
                   f'0 0 0 rg BT /F1 24 Tf 40 680 Td (SYNTHETIC PDF - PAGE {n}) Tj ET').encode()
        objects += [f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 720] /Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects)+2} 0 R >>'.encode(),
                    b'<< /Length ' + str(len(content)).encode() + b' >>\nstream\n' + content + b'\nendstream']
    result = bytearray(b'%PDF-1.7\n')
    offsets = [0]
    for n, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result += f'{n} 0 obj\n'.encode() + obj + b'\nendobj\n'
    start = len(result)
    result += f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode()
    result += b''.join(f'{offset:010} 00000 n \n'.encode() for offset in offsets[1:])
    result += f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode()
    return bytes(result)


@pytest.fixture(params=['', '/lcsw'])
def reader_browser(request, tmp_path, monkeypatch):
    import app as app_mod
    prefix = request.param
    bank = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/fixture-bank.json').read_text())
    for item in bank['items']:
        item['source_reference'] = PDF_NAME + ' printed page 77 (PDF p. 2)'
    fixture_bank = tmp_path / 'synthetic-bank.json'
    fixture_bank.write_text(json.dumps(bank))
    client, _ = _mk_app(tmp_path, monkeypatch, str(fixture_bank))
    _signup_paid(client, email='qa.pdf@example.com', first='Synthetic', last='Reader')
    sources = tmp_path / 'synthetic-sources'
    sources.mkdir()
    (sources / PDF_NAME).write_bytes(synthetic_pdf())
    monkeypatch.setattr(app_mod, 'SOURCE_DIR', str(sources))
    wsgi = app_mod.app if not prefix else DispatcherMiddleware(lambda e, s: (s('404 Not Found', []), [b''])[1], {prefix: app_mod.app})
    server = make_server('127.0.0.1', 0, wsgi, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        cookie = client.get_cookie('session')
        assert cookie is not None
        with sync_playwright() as playwright:
            bundled = '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'
            executable = os.environ.get('CLICKCERT_TEST_CHROMIUM') or (bundled if Path(bundled).exists() else playwright.chromium.executable_path)
            browser = playwright.chromium.launch(executable_path=executable, headless=True, args=['--no-sandbox'])
            try:
                context = browser.new_context(viewport={'width': 1280, 'height': 900})
                context.add_cookies([{'name': 'session', 'value': cookie.value, 'url': origin}])
                # Same-origin failures stay visible. No tracker or font traffic leaves QA.
                context.route('https://**/*', lambda route: route.fulfill(status=200, body=''))
                page = context.new_page()
                page.set_default_timeout(5000)
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text + ' [' + message.location.get('url', '') + ']') if message.type == 'error' else None)
                yield page, context, origin + prefix, errors, sources
            finally:
                browser.close()  # closes owned contexts even if setup failed
    finally:
        server.shutdown()
        thread.join(timeout=5)


def reveal_source(page, base, *, navigate=True):
    if navigate:
        page.goto(base + '/practice/next')
    expect(page.locator('#fb-region .source-dl')).to_have_count(0)
    page.locator('#opt-A').check()
    with page.expect_response('**/practice/answer'):
        page.locator('#submit-btn').click()
    page.locator('.rationale summary').click()
    link = page.locator('#fb-region .source-dl')
    expect(link).to_be_visible()
    return link


@pytest.mark.parametrize('width,height', [(320, 640), (390, 844), (600, 800), (844, 390)])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_mobile_reader_is_pdf_first_with_bottom_actions(reader_browser, width, height, theme):
    page, _, base, errors, _ = reader_browser
    page.set_viewport_size({'width': width, 'height': height})
    link = reveal_source(page, base)
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    toolbar = page.locator('.source-toolbar')
    viewport = page.locator('#source-viewport')
    bar = toolbar.bounding_box()
    view = viewport.bounding_box()
    assert view['y'] == 0
    assert view['height'] >= height - 80
    assert view['y'] + view['height'] <= bar['y'] + 1
    assert abs(bar['y'] + bar['height'] - height) <= 1
    assert toolbar.locator('button:visible').evaluate_all('(els) => els.map(el => el.id)') == [
        'source-previous', 'source-next', 'source-zoom-out', 'source-zoom-in', 'source-close']
    for selector in ['#source-page', '#source-fit', '#source-download', '#source-zoom', '#source-page-total']:
        expect(page.locator(selector)).to_be_hidden()
    for button in toolbar.locator('button:visible').all():
        box = button.bounding_box()
        assert box['width'] >= 44 and box['height'] >= 44
        icon = button.locator('svg.source-action-icon')
        expect(icon).to_be_visible()
        expect(button.locator('.source-action-glyph')).to_be_hidden()
        # Measure the actual vector geometry, not a font's baseline/line box.
        centers = icon.evaluate('''svg => {
            const button = svg.closest('button').getBoundingClientRect();
            const path = svg.querySelector('path');
            const box = path.getBBox();
            const center = new DOMPoint(box.x + box.width / 2, box.y + box.height / 2)
                .matrixTransform(path.getScreenCTM());
            return {dx: center.x - (button.x + button.width / 2),
                    dy: center.y - (button.y + button.height / 2)};
        }''')
        assert abs(centers['dx']) <= .5 and abs(centers['dy']) <= .5, centers
    page.locator('#source-next').click()
    expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
    expect(page.locator('#source-close')).to_be_focused()
    fit = page.locator('#source-canvas').bounding_box()['width']
    page.locator('#source-zoom-in').click()
    expect(page.locator('#source-canvas')).to_have_css('width', f'{fit * 1.25:g}px')
    page.locator('#source-zoom-out').click()
    expect(page.locator('#source-canvas')).to_have_css('width', f'{fit:g}px')
    page.locator('#source-close').focus()
    page.keyboard.press('Tab')
    expect(viewport).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(page.locator('#source-close')).to_be_focused()
    assert page.locator('#source-reader').evaluate('el => el.scrollWidth <= el.clientWidth')
    # Crossing the breakpoint preserves the page and never strands focus on a hidden field.
    page.set_viewport_size({'width': 1280, 'height': 900})
    expect(page.locator('#source-page')).to_be_visible()
    page.locator('#source-page').focus()
    page.set_viewport_size({'width': width, 'height': height})
    expect(page.locator('#source-close')).to_be_focused()
    expect(page.locator('#source-page')).to_have_value('3')
    page.locator('#source-close').click()
    expect(link).to_be_focused()
    assert not errors


def test_original_pdf_renders_at_cited_page_after_ajax(reader_browser):
    page, _, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    assert link.evaluate("el => getComputedStyle(el, '::after').content") == '" ↗"'
    worker_urls = []
    page.on('worker', lambda worker: worker_urls.append(worker.url))
    link.click()
    expect(page.locator('#source-reader')).to_be_visible()
    expect(page.locator('#source-page')).to_have_value('2')
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    canvas = page.locator('#source-canvas')
    expect(canvas).to_be_visible()
    assert canvas.evaluate('el => el.width > 100 && el.height > 100')
    # Page 2's red vector rectangle proves real parsing/worker/canvas paint.
    assert canvas.evaluate('''el => { const c=el.getContext('2d'); const p=c.getImageData(Math.floor(el.width*.5),Math.floor(el.height*.2),1,1).data; return p[0]>p[1]*2 && p[0]>p[2]*1.5; }''')
    assert len(worker_urls) == 1 and '/vendor/pdfjs/6.4.299/pdf.worker.min.mjs' in worker_urls[0]
    assert not errors


@pytest.mark.parametrize('width', [390, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_reader_controls_focus_and_responsive_layout(reader_browser, tmp_path, width, theme):
    page, _, base, errors, _ = reader_browser
    page.set_viewport_size({'width': width, 'height': 900})
    link = reveal_source(page, base)
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    link.focus()
    page.keyboard.press('Enter')
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    expect(page.locator('#source-close')).to_be_focused()
    page.get_by_role('button', name='Previous PDF page', exact=True).click()
    expect(page.locator('#source-status')).to_have_text('PDF page 1 of 3')
    expect(page.get_by_role('button', name='Previous PDF page', exact=True)).to_be_disabled()
    expect(page.get_by_role('button', name='Previous PDF page', exact=True)).to_have_css('cursor', 'not-allowed')
    expect(page.get_by_role('button', name='Previous PDF page', exact=True)).to_have_css('opacity', '0.5')
    page.get_by_role('button', name='Next PDF page', exact=True).click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    if width == 1280:
        # Desktop keeps its original text glyphs and control presentation.
        for id, glyph in [('previous', '‹'), ('next', '›'), ('zoom-out', '−'), ('zoom-in', '+'), ('close', '×')]:
            button = page.locator('#source-' + id)
            expect(button.locator('.source-action-glyph')).to_be_visible()
            expect(button.locator('.source-action-glyph')).to_have_text(glyph)
            expect(button.locator('.source-action-icon')).to_be_hidden()
        field = page.get_by_role('spinbutton', name='PDF page', exact=True)
        expect(field).to_have_css('font-size', '16px')
        expect(field).to_have_css('border-radius', '14px')
        expect(field).to_have_css('background-color', 'rgb(255, 255, 255)' if theme == 'light' else 'rgb(30, 32, 39)')
        field.fill('3'); field.press('Enter')
        expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
        expect(page.get_by_role('button', name='Next PDF page', exact=True)).to_be_disabled()
        field.fill('999'); field.press('Enter')
        expect(page.locator('#source-status')).to_have_text('Enter a PDF page from 1 to 3.')
        expect(field).to_have_value('3')
    else:
        page.get_by_role('button', name='Next PDF page', exact=True).click()
        expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
        expect(page.get_by_role('button', name='Next PDF page', exact=True)).to_be_disabled()
    canvas = page.locator('#source-canvas')
    fit_width = canvas.bounding_box()['width']
    page.get_by_role('button', name='Zoom in', exact=True).click()
    expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
    expect(canvas).to_have_css('width', f'{fit_width * 1.25}px')
    page.get_by_role('button', name='Zoom out', exact=True).click()
    expect(canvas).to_have_css('width', f'{fit_width}px')
    if width == 1280:
        page.get_by_role('button', name='Zoom in', exact=True).click()
        page.get_by_role('button', name='Fit width', exact=True).click()
        expect(canvas).to_have_css('width', f'{fit_width}px')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    rect = page.locator('#source-reader').bounding_box()
    if width == 390:
        assert rect == {'x': 0, 'y': 0, 'width': 390, 'height': 900}
    else:
        assert rect['width'] >= 1100 and rect['height'] >= 800
    assert page.locator('#source-reader').evaluate('el => el.scrollWidth <= el.clientWidth')
    assert page.locator('#source-reader').evaluate('el => getComputedStyle(el).backgroundColor') == ('rgb(255, 255, 255)' if theme == 'light' else 'rgb(30, 32, 39)')
    for control in page.locator('#source-reader button:visible, #source-reader input:visible, #source-download:visible').all():
        box = control.bounding_box()
        assert box['height'] >= 44 and box['width'] >= 44
    # Native modal inertness plus explicit boundary wrap keep focus contained.
    page.locator('#source-close').focus()
    page.keyboard.press('Tab' if width == 390 else 'Shift+Tab')
    expect(page.locator('#source-viewport')).to_be_focused()
    page.keyboard.press('Shift+Tab' if width == 390 else 'Tab')
    expect(page.locator('#source-close')).to_be_focused()
    page.locator('#source-viewport').focus()
    page.keyboard.press('PageDown')  # content scroll stays local
    screenshot = tmp_path / f'synthetic-reader-{theme}-{width}.png'
    page.screenshot(path=str(screenshot))
    page.keyboard.press('Escape')
    expect(page.locator('#source-reader')).to_be_hidden()
    expect(link).to_be_focused()
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    page.locator('#source-close').click()
    expect(page.locator('#source-reader')).to_be_hidden()
    expect(link).to_be_focused()
    if width == 1280:
        link.click()
        expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
        page.mouse.click(3, 3)
        expect(page.locator('#source-reader')).to_be_hidden()
        expect(link).to_be_focused()
    assert page.evaluate('document.body.style.overflow') == ''
    assert not errors


@pytest.mark.parametrize('activation', ['keyboard', 'mouse'])
@pytest.mark.parametrize('control_id', ['previous', 'next', 'zoom-out', 'zoom-in'])
def test_focused_boundary_control_moves_focus_before_disabling(reader_browser, activation, control_id):
    page, _, base, errors, _ = reader_browser
    page.set_viewport_size({'width': 390 if activation == 'keyboard' else 1280, 'height': 900})
    link = reveal_source(page, base)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    control = page.locator('#source-' + control_id)
    canvas = page.locator('#source-canvas')
    fit_width = canvas.bounding_box()['width']
    # Capture the moment focus reaches Close: it must precede disabling the
    # active button, not repair a focus loss to BODY after the fact.
    page.evaluate('''id => {
      window.__sourceBoundaryFocus = [];
      document.getElementById('source-close').addEventListener('focus', () => {
        window.__sourceBoundaryFocus.push(document.getElementById('source-' + id).disabled);
      });
    }''', control_id)
    for _ in range(12):
        if control.is_disabled():
            break
        control.focus()
        if activation == 'keyboard':
            page.keyboard.press('Enter')
        else:
            control.click()
        expect(page.locator('#source-viewport')).to_have_attribute('aria-busy', 'false')
    expect(control).to_be_disabled()
    expect(page.locator('#source-close')).to_be_focused()
    assert page.evaluate('window.__sourceBoundaryFocus') == [False]
    if control_id in ['previous', 'next']:
        target_page = 1 if control_id == 'previous' else 3
        expect(page.locator('#source-status')).to_have_text(f'PDF page {target_page} of 3')
    else:
        limit = .5 if control_id == 'zoom-out' else 3
        expect(canvas).to_have_css('width', f'{fit_width * limit:g}px')
        expect(page.locator('#source-page')).to_have_value('2')
    assert page.locator('#source-reader').evaluate('el => el.contains(document.activeElement)')
    # Both directions continue to trap focus after the boundary transition.
    page.keyboard.press('Tab' if activation == 'keyboard' else 'Shift+Tab')
    expect(page.locator('#source-viewport')).to_be_focused()
    page.keyboard.press('Shift+Tab' if activation == 'keyboard' else 'Tab')
    expect(page.locator('#source-close')).to_be_focused()
    assert not errors


@pytest.mark.parametrize('pdf_page', ['', '999'])
def test_missing_or_invalid_pdf_index_has_honest_fallback(reader_browser, pdf_page):
    page, _, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    link.evaluate('(el, value) => el.dataset.pdfPage = value', pdf_page)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 1 of 3')
    expected = ('No exact PDF page is provided. Opened PDF page 1; use the citation to locate the passage.'
                if not pdf_page else 'Cited PDF page 999 is unavailable in this file. Opened PDF page 1.')
    expect(page.locator('#source-location')).to_have_text(expected)
    expect(page.locator('#source-citation')).to_have_text(PDF_NAME + ' printed page 77 (PDF p. 2)')
    assert not errors


def test_corrupt_pdf_error_is_recoverable_without_leaking_details(reader_browser):
    page, _, base, errors, sources = reader_browser
    link = reveal_source(page, base)
    (sources / PDF_NAME).write_bytes(b'Not a PDF; SYNTHETIC invalid fixture')
    link.click()
    expect(page.locator('#source-error')).to_have_text('This source could not be loaded. Try again or download the original. If your session expired, sign in again.')
    expect(page.locator('#source-canvas')).to_be_hidden()
    expect(page.locator('#source-page')).to_be_disabled()
    expect(page.locator('#source-download')).to_have_attribute('href', base + '/sources/' + PDF_NAME)
    expect(page.locator('#source-viewport')).to_have_attribute('aria-busy', 'false')
    (sources / PDF_NAME).write_bytes(synthetic_pdf())
    page.get_by_role('button', name='Try again', exact=True).click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    expect(page.locator('#source-error')).to_be_hidden()
    expect(page.locator('#source-close')).to_be_focused()
    assert not errors


@pytest.mark.parametrize('asset', ['pdf.min.mjs', 'pdf.worker.min.mjs'])
@pytest.mark.parametrize('repeat', ['retry', 'reopen'])
def test_cached_reader_start_failure_offers_working_reload(reader_browser, tmp_path, asset, repeat):
    page, _, base, errors, _ = reader_browser
    page.set_viewport_size({'width': 390 if repeat == 'reopen' else 1280, 'height': 900})
    link = reveal_source(page, base)
    unavailable = True
    requests = []

    def serve_asset(route):
        requests.append(route.request.url)
        if unavailable:
            route.fulfill(status=503, content_type='text/javascript', body='// Synthetic temporary outage')
        else:
            route.continue_()

    page.route('**/' + asset, serve_asset)
    link.click()
    expect(page.locator('#source-error')).to_be_visible()
    expect(page.locator('#source-canvas')).to_be_hidden()
    assert requests and all(url == base + '/static/vendor/pdfjs/6.4.299/' + asset for url in requests)
    unavailable = False  # Asset availability is restored; browser module failures remain cached.
    failed_requests = len(requests)
    if repeat == 'retry':
        page.get_by_role('button', name='Try again', exact=True).click()
    else:
        page.keyboard.press('Escape')
        expect(link).to_be_focused()
        link.click()
    expect(page.locator('#source-error')).to_have_text(
        'This source still could not be loaded. Reload the page and reopen this source'
        + (', or download the original' if repeat == 'retry' else '')
        + '. If your session expired, sign in again.')
    reload_button = page.get_by_role('button', name='Reload page', exact=True)
    expect(reload_button).to_be_visible()
    expect(page.locator('#source-close')).to_be_focused()
    expect(page.locator('#source-canvas')).to_be_hidden()
    expect(page.locator('#source-download')).to_have_attribute('href', base + '/sources/' + PDF_NAME)
    assert page.locator('#source-reader').evaluate('el => el.scrollWidth <= el.clientWidth')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(tmp_path / 'reload-required.png'))
    # Only the deliberately induced asset 503 may be present; never suppress
    # other same-origin diagnostics or errors after the recovery navigation.
    assert all('503' in error and '/vendor/pdfjs/6.4.299/' + asset in error for error in errors), errors
    errors.clear()
    worker_urls = []
    page.on('worker', lambda worker: worker_urls.append(worker.url))
    with page.expect_navigation(url=base + '/practice/next'):
        if repeat == 'retry':
            reload_button.focus()
            page.keyboard.press('Enter')
        else:
            reload_button.click()
    expect(page.locator('#source-reader')).to_be_hidden()
    # Do not navigate a second time: the offered reload itself must recover.
    reveal_source(page, base, navigate=False).click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    expect(page.locator('#source-error')).to_be_hidden()
    expect(page.locator('#source-close')).to_be_focused()
    assert len(requests) > failed_requests
    assert worker_urls == [base + '/static/vendor/pdfjs/6.4.299/pdf.worker.min.mjs']
    assert page.locator('#source-canvas').evaluate('''el => {
      const p=el.getContext('2d').getImageData(Math.floor(el.width*.5),Math.floor(el.height*.2),1,1).data;
      return p[0]>p[1]*2 && p[0]>p[2]*1.5;
    }''')
    assert not errors


def test_fit_width_tracks_resize_without_moving_page(reader_browser):
    page, _, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(page.locator('#source-canvas')).to_have_css('width', '358px')
    expect(page.locator('#source-page')).to_have_value('2')
    page.set_viewport_size({'width': 1280, 'height': 900})
    expect(page.locator('#source-canvas')).to_have_css('width', '1166px')
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    assert not errors


def test_close_during_load_and_rapid_reopen_ignores_stale_document(reader_browser):
    page, _, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    page.evaluate('''() => {
      const original = window.fetch;
      window.__sourceRequests = 0;
      window.fetch = async (...args) => {
        if (String(args[0]).includes('/sources/')) {
          window.__sourceRequests++;
          if (window.__sourceRequests === 1) await new Promise(resolve => window.__releaseSource = resolve);
        }
        return original(...args);
      };
    }''')
    link.click()
    page.wait_for_function('window.__sourceRequests === 1')
    expect(page.locator('#source-status')).to_have_text('Loading original PDF…')
    expect(page.locator('#source-page')).to_be_disabled()
    page.keyboard.press('Escape')
    expect(page.locator('#source-reader')).to_be_hidden()
    expect(link).to_be_focused()
    link.evaluate("el => el.dataset.pdfPage = '3'")
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
    page.evaluate('window.__releaseSource()')
    # Exercise cancellation while actual PDF.js render tasks race over one canvas.
    page.evaluate('''() => {
      for (let i=0; i<5; i++) {
        document.getElementById('source-zoom-in').click();
        document.getElementById('source-zoom-out').click();
      }
      document.getElementById('source-previous').click();
    }''')
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    expect(page.locator('#source-canvas')).to_be_visible()
    page.keyboard.press('Escape')
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 3 of 3')
    assert not errors


def test_original_download_and_no_javascript_fallback(reader_browser):
    page, context, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    with page.expect_download() as captured:
        page.locator('#source-download').click()
    download = captured.value
    assert download.suggested_filename == PDF_NAME
    assert Path(download.path()).read_bytes() == synthetic_pdf()
    browser = context.browser
    assert browser is not None
    no_js = browser.new_context(java_script_enabled=False, storage_state=context.storage_state())
    try:
        no_js.route('https://**/*', lambda route: route.fulfill(status=200, body=''))
        fallback = no_js.new_page()
        fallback.goto(base + '/practice/next')
        fallback.locator('#opt-A').check()
        fallback.locator('#submit-btn').click()
        rationale = fallback.locator('.rationale')
        if rationale.get_attribute('open') is None:
            rationale.locator('summary').click()
        expect(fallback.locator('#source-reader')).to_be_hidden()
        with fallback.expect_download() as captured:
            fallback.locator('.source-dl').click()
        assert captured.value.suggested_filename == PDF_NAME
        assert Path(captured.value.path()).read_bytes() == synthetic_pdf()
    finally:
        no_js.close()
    assert not errors


def test_expired_session_does_not_expose_pdf_through_reader(reader_browser):
    page, context, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    assert context.request.get(base + '/sources/not-allowed.pdf').status == 404
    context.clear_cookies()
    response = context.request.get(base + '/sources/' + PDF_NAME, max_redirects=0)
    assert response.status == 302 and '/login' in response.headers['location']
    link.click()
    expect(page.locator('#source-error')).to_be_visible()
    expect(page.locator('#source-canvas')).to_be_hidden()
    assert not errors


@pytest.mark.parametrize('failure', ['missing', 'worker'])
def test_missing_file_or_worker_has_safe_dismissible_error(reader_browser, failure):
    page, _, base, errors, sources = reader_browser
    link = reveal_source(page, base)
    if failure == 'missing':
        (sources / PDF_NAME).unlink()
        expected_url = '/sources/' + PDF_NAME
    else:
        page.route('**/pdf.worker.min.mjs', lambda route: route.fulfill(status=404, body=''))
        expected_url = '/vendor/pdfjs/6.4.299/pdf.worker.min.mjs'
    link.click()
    expect(page.locator('#source-error')).to_be_visible()
    expect(page.locator('#source-canvas')).to_be_hidden()
    expect(page.locator('#source-close')).to_be_focused()
    page.keyboard.press('Escape')
    expect(link).to_be_focused()
    # Deliberately induced 404s are asserted, not silently discarded. Every
    # other console/page error remains a failure, including same-origin errors.
    assert all('404' in error and expected_url in error for error in errors), errors


def test_reader_is_shared_by_results_and_immutable_admin_review(reader_browser):
    import re
    import db as db_mod
    page, context, base, errors, _ = reader_browser
    page.goto(base + '/practice/next')
    csrf = page.locator('meta[name="csrf-token"]').get_attribute('content')
    started = context.request.post(base + '/mock/start', form={'csrf_token': csrf}, max_redirects=0)
    assert started.status == 302
    match = re.search(r'/mock/(\d+)$', started.headers['location'])
    assert match is not None
    aid = match.group(1)
    completed = context.request.post(base + '/mock/' + aid + '/submit', form={'csrf_token': csrf}, max_redirects=0)
    assert completed.status == 302
    page.goto(base + '/results/' + aid)
    page.locator('ol.review details summary').first.click()
    page.locator('ol.review .source-dl').first.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    page.keyboard.press('Escape')
    # This is the exact newly-created synthetic identity in this fixture DB,
    # never a pre-existing/admin/Demo profile. No content/revision writes.
    with db_mod.connect() as conn:
        changed = conn.execute("UPDATE profiles SET role='admin' WHERE email=?", ('qa.pdf@example.com',))
        assert changed.rowcount == 1
    page.goto(base + '/admin/question-feedback/FIX-001')
    page.locator('.review-content .source-dl').click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    assert not errors


def test_render_failure_keeps_focus_on_safe_close(reader_browser):
    page, _, base, errors, _ = reader_browser
    link = reveal_source(page, base)
    link.click()
    expect(page.locator('#source-status')).to_have_text('PDF page 2 of 3')
    # Fault-inject canvas allocation, not the PDF.js parser/worker or success.
    page.locator('#source-canvas').evaluate('el => el.getContext = () => null')
    page.locator('#source-next').click()
    expect(page.locator('#source-error')).to_be_visible()
    expect(page.locator('#source-close')).to_be_focused()
    page.keyboard.press('Escape')
    expect(link).to_be_focused()
    assert not errors
