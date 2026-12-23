"""Local-only real Chromium free-tier interactions; synthetic fixture identity."""
import os
from pathlib import Path
import threading

import pytest
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

import db
from test_app import _mk_app, _signup


def _srgb_luminance(channels):
    """WCAG relative luminance for an sRGB channel triple (0-255)."""
    def linear(value):
        value /= 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
    r, g, b = channels
    return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b)


def _assert_cta_contrast(page, locator):
    """WCAG contrast of the CTA label against its computed background."""
    style = locator.evaluate(
        "e => { const s = getComputedStyle(e); return [s.color, s.backgroundColor]; }")
    def channels(value):
        inner = value[value.index('(') + 1:value.index(')')]
        return [float(part) for part in inner.split(',')[:3]]
    l1 = _srgb_luminance(channels(style[0]))
    l2 = _srgb_luminance(channels(style[1]))
    ratio = (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
    assert ratio >= 4.5, (style, ratio)


@pytest.fixture
def free_browser(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='browser-free@example.com')
    from werkzeug.middleware.dispatcher import DispatcherMiddleware
    server = make_server('127.0.0.1', 0, DispatcherMiddleware(client.application, {'/lcsw': client.application}), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            bundled = '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'
            executable = os.environ.get('CLICKCERT_TEST_CHROMIUM') or (bundled if Path(bundled).exists() else pw.chromium.executable_path)
            browser = pw.chromium.launch(headless=True, executable_path=executable, args=['--no-sandbox'])
            try:
                context = browser.new_context()
                context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value, 'url': base}])
                page = context.new_page()
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.fulfill(status=200, body=''))
                yield page, base, client
                context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.parametrize('theme,width', [('light', 390), ('dark', 390), ('light', 1280), ('dark', 1280)])
def test_navigation_card_shows_current_access(free_browser, theme, width):
    page, base, _ = free_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    page.goto(base + '/app')
    if width < 481:
        page.get_by_role('button', name='Open menu').click()
    else:
        page.locator('#sidenav').hover()
    badge = page.locator('#sidenav-user-card .sn-access-badge')
    expect(badge).to_be_visible()
    expect(badge).to_have_text('Free Access')
    assert badge.evaluate('e => getComputedStyle(e).borderRadius') != '0px'
    with db.connect() as conn:
        db.set_subscription_active(conn, 1, True)
    page.reload()
    expect(badge).to_have_text('Full Access')
    with db.connect() as conn:
        db.set_subscription_active(conn, 1, False)
        db.create_pending_purchase(conn, 1, 'fixture-nav-checkout')
        db.mark_purchase_paid(conn, 'fixture-nav-checkout')
    page.reload()
    expect(badge).to_have_text('Full Access')


@pytest.mark.parametrize('theme,width', [('light',390), ('dark',390), ('light',1280), ('dark',1280)])
def test_free_dashboard_states_and_safe_navigation(free_browser, theme, width, tmp_path):
    from free_tier import free_qids
    import importer
    page, base, client = free_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    out = tmp_path / 'free-dashboard-evidence'
    out.mkdir()
    with db.connect() as conn:
        bank = importer.current_bank(conn)
        rows = list(conn.execute('SELECT * FROM question_bank WHERE bank_hash=? ORDER BY qid', (bank,)))
        sample = [q for q in rows if q['qid'] in free_qids(conn, bank)]
    def assert_secondary_button(locator):
        assert locator.bounding_box()['height'] >= 44
        style = locator.evaluate('''e => { const s = getComputedStyle(e); return {
            border: s.borderTopStyle, width: parseFloat(s.borderTopWidth),
            decoration: s.textDecorationLine, radius: parseFloat(s.borderRadius)
        }; }''')
        assert style['border'] == 'solid' and style['width'] >= 1
        assert style['decoration'] == 'none' and style['radius'] > 0
        locator.focus()
        assert locator.evaluate('e => getComputedStyle(e).outlineStyle') != 'none'
        # Theme-reactive default: light card in the light theme, dark in dark.
        default_bg = locator.evaluate('e => getComputedStyle(e).backgroundColor')
        channels = [float(v) for v in
                    default_bg[default_bg.index('(') + 1:default_bg.index(')')].split(',')[:3]]
        luminance = (0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]) / 255
        assert (luminance > 0.5) if theme == 'light' else (luminance < 0.5), default_bg
        # A real hover state changes the background (accent-soft on both
        # themes). The global button rule transitions background for .15s,
        # so a computed read immediately after hover can still show the
        # pre-hover value: rely on the retrying locator assertion.
        locator.hover()
        expect(locator).not_to_have_css('background-color', default_bg)
    for count in (0, 29, 30):
        if count:
            with db.connect() as conn:
                for i, q in enumerate(sample[:count]):
                    conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                                 (1,bank,q['qid'],q['section'],q['domain'],q['topic'],'correct' if i % 2 else 'incorrect','A',count))
                conn.commit()
        page.mouse.move(0, 0)
        page.goto(base + '/app')
        expect(page.get_by_text(f'{count} of 30 questions answered', exact=True)).to_be_visible()
        expect(page.locator('#free-overview')).to_have_count(int(count == 30))
        if count == 30:
            # v1.7.8 completion cap: card replaces the welcome action.
            expect(page.get_by_text('Free sample complete', exact=True)).to_be_visible()
            expect(page.get_by_text("You've completed your free sample")).to_be_visible()
            expect(page.locator('#cap-sample-progress')).to_be_visible()
            assert page.locator('#cap-sample-progress').evaluate('e => e.ariaLabel') == 'Free sample answered'
            assert page.locator('.free-practice-cta').count() == 0
            assert page.locator('.free-section a').count() == 0
            assert page.locator('.free-section').count() == 6
        else:
            expect(page.locator('.free-practice-cta')).to_be_visible()
            expect(page.locator('#free-sample-progress')).to_be_visible()
            assert page.locator('.free-section a').count() == 0
        if count != 30:
            cta = page.locator('.free-practice-cta')
            assert cta.bounding_box()['height'] >= 44
            # The CTA anchor now transitions background .15s (matching
            # button.primary), and the dark theme flip can land after first
            # paint: a one-shot string compare raced a mid-transition read in
            # full-suite runs. Resolve the token, then assert equality with
            # the retrying expectation (settle before reading), keeping the
            # assertion's exact-equality strength.
            probe_accent = page.evaluate('''() => {
                const probe = document.createElement('span');
                probe.style.backgroundColor = 'var(--accent)';
                document.body.append(probe);
                const value = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return value;
            }''')
            expect(cta).to_have_css('background-color', probe_accent)
            assert cta.evaluate('(e) => getComputedStyle(e).backgroundColor') != 'rgba(0, 0, 0, 0)'
            cta.click()
            expect(page.get_by_text('Free practice', exact=True)).to_be_visible()
            expect(page.get_by_role('button', name='Start Practice')).to_be_visible()
        else:
            # The capped dashboard CTA is the same styled action in both themes.
            cta = page.locator('.cap-cta')
            assert cta.bounding_box()['height'] >= 46
            _assert_cta_contrast(page, cta)
            assert page.locator('#free-overview').count() == 1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(out / f'dashboard-{count}-{theme}-{width}.png'), full_page=True)
    # Completed-flow navigation checks for the capped profile: the completed
    # practice page shows the card and section summary, no start affordance.
    page.goto(base + '/practice')
    expect(page.locator('.cap-card')).to_be_visible()
    expect(page.get_by_text('Your free sample is complete')).to_be_visible()
    assert page.locator('.cap-sections li').count() == 6
    assert page.locator('.pool-panel, .preview-panel, .start-btn').count() == 0
    assert page.locator('script[src*="pool.js"]').count() == 0
    view_overview = page.get_by_role('link', name='View your section overview')
    assert view_overview.bounding_box()['height'] >= 44
    page.goto(base + '/practice/next?filter=1A')
    expect(page.locator('form#qform')).to_have_count(0)
    expect(page.locator('.cap-card')).to_be_visible()
    page.locator('.cap-secondary').click()
    expect(page.locator('.cap-card')).to_be_visible()
    assert page.url.rstrip('/') == base + '/app'
    for mount in ('', '/lcsw'):
        source = base + mount + '/practice?filter=1B&from=sample'
        page.goto(source)
        if width == 390:
            page.get_by_role('button', name='Open menu', exact=True).click()
        page.locator(f'.sidenav-link[href="{mount}/analytics"]').click()
        expect(page.locator('#upgrade-dialog')).to_be_visible()
        expect(page.locator('#upgrade-back')).to_have_attribute('data-return-url', mount + '/practice?filter=1B&from=sample')
        assert_secondary_button(page.locator('#upgrade-back'))
        expect(page.get_by_role('button', name='Go Back', exact=True)).to_be_visible()
        page.locator('#upgrade-back').click()
        # The completed practice page is itself the return target (capped).
        expect(page.locator('.cap-card')).to_be_visible()
        assert page.url == source
        page.goto(base + mount + '/mock/123')
        page.locator('#upgrade-back').click()
        expect(page.locator('.cap-card')).to_be_visible()
        assert page.url == base + mount + '/app'
    assert not errors


@pytest.mark.parametrize('theme,width', [('light',390), ('dark',390), ('light',1280), ('dark',1280)])
def test_public_https_proxy_previous_page(free_browser, monkeypatch, theme, width):
    """A virtual HTTPS browser origin; every request goes ONLY to loopback HTTP.

    Same Host and HTTPS referrer as the public flow, with the existing WSGI
    middleware (no ProxyFix). No external DNS/TLS/network requests are made.
    """
    import app
    page, upstream, client = free_browser
    public = 'https://stage1.clickcert.org'
    monkeypatch.setenv('LCSWBASE_URL', public)
    observed = []
    original = app.app.wsgi_app
    def trace(environ, start_response):
        if environ['PATH_INFO'] == '/analytics':
            observed.append({key: environ.get(key) for key in (
                'wsgi.url_scheme', 'HTTP_HOST', 'HTTP_REFERER', 'HTTP_X_FORWARDED_PROTO')})
        return original(environ, start_response)
    monkeypatch.setattr(app.app, 'wsgi_app', trace)
    page.context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value, 'url': public}])
    page.unroute('**/*')
    def proxy(route):
        request = route.request
        # Only teardown-close races may be swallowed: a mid-test handler
        # failure must surface, so re-raise whenever the page is still open.
        if not request.url.startswith(public + '/'):
            try:
                route.fulfill(status=200, body='')
            except Exception as error:
                if not request.frame.page.is_closed():
                    raise
            return
        headers = dict(request.all_headers(), host='stage1.clickcert.org')
        headers['x-forwarded-proto'] = 'https'
        headers['x-forwarded-host'] = 'stage1.clickcert.org'
        try:
            response = route.fetch(url=upstream + request.url[len(public):],
                                   headers=headers, max_redirects=0)
        except Exception as error:
            if not request.frame.page.is_closed():
                raise
            return
        try:
            route.fulfill(response=response)
        except Exception as error:
            if not request.frame.page.is_closed():
                raise
    page.route('**/*', proxy)
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    for mount in ('', '/lcsw'):
        for source_path, action in [('/practice?filter=1B&from=public', 'click'),
                                    ('/options?from=public', 'escape'),
                                    ('/practice/next?filter=2A&from=public', 'backdrop')]:
            source = public + mount + source_path
            page.goto(source)
            if width == 390:
                page.get_by_role('button', name='Open menu', exact=True).click()
            page.locator(f'.sidenav-link[href="{mount}/analytics"]').click()
            expect(page.locator('#upgrade-dialog')).to_be_visible()
            assert observed[-1] == {'wsgi.url_scheme': 'http', 'HTTP_HOST': 'stage1.clickcert.org',
                                    'HTTP_REFERER': source, 'HTTP_X_FORWARDED_PROTO': 'https'}
            expect(page.locator('#upgrade-back')).to_have_attribute('data-return-url', mount + source_path)
            if action == 'click':
                page.locator('#upgrade-back').click()
            elif action == 'escape':
                page.keyboard.press('Escape')
            else:
                page.mouse.click(4, 4)
            page.wait_for_url(source)
            expect(page.locator('#upgrade-dialog')).to_have_count(0)
        # A direct entry has no previous in-app navigation target.
        page.goto(public + mount + '/analytics')
        expect(page.locator('#upgrade-back')).to_have_attribute('data-return-url', mount + '/app')
        page.locator('#upgrade-back').click()
        expect(page.locator('#free-sample-progress')).to_be_visible()
    # Park the page on a script-free in-app URL: no page-origin request can
    # still be in flight when routes detach, so context teardown cannot race
    # an outstanding route handler. (about:blank would itself raise: the app
    # theme script cannot read localStorage on a null-origin document.)
    page.goto(public + '/healthz')
    page.unroute_all(behavior='wait')
    assert not errors


@pytest.mark.parametrize('theme,width', [('light',390), ('dark',390), ('light',1280), ('dark',1280)])
def test_completed_cap_practice_page_and_cta_destination(free_browser, theme, width, tmp_path):
    """Completed /practice renders the cap card + six-section summary in both
    themes and widths; the shared CTA satisfies contrast/size and opens the
    existing Settings Subscription deeplink."""
    page, base, client = free_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    out = tmp_path / 'cap-practice-evidence'
    out.mkdir(exist_ok=True)
    import importer as importer_mod
    with db.connect() as conn:
        bank = importer_mod.current_bank(conn)
        from free_tier import free_qids
        rows = [q for q in conn.execute('SELECT * FROM question_bank WHERE bank_hash=? ORDER BY qid', (bank,))
                if q['qid'] in free_qids(conn, bank)]
        for i, q in enumerate(rows):
            conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                         (1, bank, q['qid'], q['section'], q['domain'], q['topic'],
                          'correct' if i % 2 else 'incorrect', 'A' if i % 2 else 'B', i + 1))
        conn.commit()
    page.goto(base + '/practice')
    # No start/repeat affordance and no chooser remains.
    assert page.locator('.pool-panel, .preview-panel, .start-btn').count() == 0
    assert page.locator('script[src*="pool.js"]').count() == 0
    expect(page.locator('.cap-card')).to_be_visible()
    expect(page.get_by_text('Your free sample is complete')).to_be_visible()
    assert page.locator('.cap-sections li').count() == 6
    expect(page.get_by_text('5 / 5 answered').first).to_be_visible()
    cta = page.locator('.cap-card .cap-cta')
    assert cta.bounding_box()['height'] >= 46
    _assert_cta_contrast(page, cta)
    cta.focus()
    assert cta.evaluate('e => getComputedStyle(e).outlineStyle') != 'none'
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(out / f'practice-complete-{theme}-{width}.png'), full_page=True)
    # The shared CTA opens the existing Settings Subscription deeplink.
    cta.click()
    expect(page.locator('#tab-subscription')).to_have_attribute('aria-selected', 'true')
    # Direct practice navigation never offers free practice again.
    page.goto(base + '/practice/next')
    expect(page.locator('form#qform')).to_have_count(0)
    expect(page.locator('.cap-card')).to_be_visible()
    assert not errors


def test_completed_cap_transition_final_answer_and_unlock(free_browser, tmp_path):
    """Through the real answer flow: the 30th saved answer keeps its reveal,
    rationale and optional feedback; Next must not offer more free practice;
    a same-session unlock reopens practice immediately."""
    page, base, client = free_browser
    page.set_viewport_size({'width': 1280, 'height': 900})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    out = tmp_path / 'cap-transition-evidence'
    out.mkdir(exist_ok=True)
    import importer as importer_mod
    with db.connect() as conn:
        bank = importer_mod.current_bank(conn)
        from free_tier import free_qids
        rows = [q for q in conn.execute('SELECT * FROM question_bank WHERE bank_hash=? ORDER BY qid', (bank,))
                if q['qid'] in free_qids(conn, bank)]
        for i, q in enumerate(rows[:29]):
            conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                         (1, bank, q['qid'], q['section'], q['domain'], q['topic'],
                          'correct' if i % 2 else 'incorrect', 'A', i + 1))
        conn.commit()
    page.goto(base + '/practice/next')
    expect(page.locator('#choice-group')).to_be_visible()
    page.locator('#opt-A').check()
    page.locator('#submit-btn').click()
    # Reveal, rationale and optional quality feedback survive the 30th answer.
    expect(page.locator('.qcard .result-glyph').first).to_be_visible()
    # Rationale renders collapsible (default collapsed): expanding shows it.
    page.locator('.rationale summary').click()
    expect(page.locator('.rationale-text')).to_be_visible()
    expect(page.locator('#quality-controls')).to_be_visible()
    page.locator('#skip-btn').click()
    # Next navigation must not offer free practice: the cap card replaces it.
    expect(page.locator('.cap-card')).to_be_visible()
    expect(page.get_by_text("You've completed your free sample")).to_be_visible()
    page.goto(base + '/practice')
    assert page.locator('.start-btn, .pool-panel').count() == 0
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(DISTINCT qid) c FROM practice_events '
                            "WHERE profile_id=1 AND outcome!='skipped'").fetchone()['c'] == 30
        db.set_subscription_active(conn, 1, True)
    # Same session, immediate unlock: practice opens again.
    page.goto(base + '/practice')
    expect(page.locator('.start-btn')).to_be_visible()
    page.screenshot(path=str(out / 'after-unlock-practice.png'), full_page=True)
    assert not errors


@pytest.mark.parametrize('theme,width', [('light',390), ('dark',390), ('light',1280), ('dark',1280)])
def test_upgrade_preview_modal_and_paid_unlock(free_browser, theme, width, tmp_path):
    page, base, client = free_browser
    page.set_viewport_size({'width':width,'height':900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    for destination in ('analytics', 'mock'):
        page.goto(base + '/' + destination)
        dialog = page.locator('#upgrade-dialog')
        expect(dialog).to_be_visible()
        assert page.locator('.upgrade-preview').evaluate('(e) => e.inert && getComputedStyle(e).filter === "blur(6px)"')
        assert dialog.evaluate('(e) => e.contains(document.activeElement)')
        for _ in range(8):
            page.keyboard.press('Tab')
            assert dialog.evaluate('(e) => e.contains(document.activeElement)')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert dialog.bounding_box()['width'] <= width
        out = tmp_path / 'free-tier-evidence'
        out.mkdir(exist_ok=True)
        page.screenshot(path=str(out / f'{destination}-{theme}-{width}.png'))
        expect(page.locator('#upgrade-back')).to_be_focused()
        page.keyboard.press('Escape')
        expect(page.locator('#free-sample-progress')).to_be_visible()
        page.goto(base + '/' + destination)
        page.mouse.click(4, 4)
        expect(page.locator('#free-sample-progress')).to_be_visible()
        page.goto(base + '/' + destination)
        dialog.get_by_role('link', name='Upgrade Now').click()
        expect(page.locator('#tab-subscription')).to_have_attribute('aria-selected', 'true')
    page.goto(base + '/practice')
    expect(page.get_by_text('Free practice', exact=True)).to_be_visible()
    page.get_by_role('button', name='Start Practice').click()
    expect(page.locator('#choice-group')).to_be_visible()
    with db.connect() as conn:
        db.set_subscription_active(conn, 1, True)
    page.goto(base + '/app')
    expect(page.locator('#free-sample-progress')).to_have_count(0)
    page.get_by_role('link', name='Take a baseline mock exam', exact=True).click()
    expect(page.locator('.mock-start')).to_be_visible()
    if width == 390:
        page.get_by_role('button', name='Open menu', exact=True).click()
    page.locator('.sidenav-link[href="/analytics"]').click()
    expect(page.locator('#upgrade-dialog')).to_have_count(0)
    assert page.url == base + '/analytics'
    assert not errors
