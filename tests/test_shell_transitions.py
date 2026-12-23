"""Chromium regressions for first-paint theme, practice focus and rail motion."""
import pytest
from playwright.sync_api import expect

from test_free_tier_browser import free_browser


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_theme_ready_without_footer_script(free_browser, theme):
    page, base, _ = free_browser
    page.emulate_media(color_scheme='dark' if theme == 'light' else 'light')
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    # A slow footer script must not leave the first rendered document light.
    page.route('**/static/menu.js*', lambda route: route.fulfill(body=''))
    page.goto(base + '/practice')
    assert page.evaluate('document.documentElement.dataset.theme') == theme
    expect(page.locator('html')).to_have_css('background-color',
        'rgb(21, 22, 27)' if theme == 'dark' else 'rgb(251, 251, 249)')
    expect(page.locator('html')).to_have_css('overscroll-behavior-y', 'auto')


@pytest.mark.parametrize('width', [481, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_rail_icons_do_not_snap_during_collapse(free_browser, width, theme):
    page, base, _ = free_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    page.goto(base + '/practice')
    page.mouse.move(width - 10, 200)
    page.wait_for_timeout(300)
    shell_x = page.locator('#sn-shell').bounding_box()['x']
    page.locator('.sidenav-link').first.hover()
    page.wait_for_timeout(300)
    # Sample every animation frame, not just the correct final position.
    page.evaluate('''() => {
      window.railFrames = [];
      const start = performance.now();
      function sample(now) {
        window.railFrames.push([...document.querySelectorAll('.sidenav-link .sn-ic, .sidenav-user .menu-avatar')]
          .filter(e => getComputedStyle(e).display !== 'none')
          .map(e => { const r = e.getBoundingClientRect(); return [r.x, r.y]; }));
        if (now - start < 350) requestAnimationFrame(sample);
      }
      requestAnimationFrame(sample);
    }''')
    page.mouse.move(width - 10, 200)
    page.wait_for_timeout(400)
    frames = page.evaluate('railFrames')
    assert len(frames) >= 5
    for i in range(len(frames[0])):
        for axis in (0, 1):
            values = [frame[i][axis] for frame in frames]
            assert max(values) - min(values) < 1, (i, axis, values)
    assert page.locator('#sn-shell').bounding_box()['x'] == shell_x
    expect(page.locator('#sidenav')).to_have_css('width', '66px')
    expect(page.locator('.sn-label').first).to_have_css('max-width', '0px')


@pytest.mark.parametrize('width', [390, 1280])
def test_answer_focus_does_not_scroll_to_next(free_browser, width):
    page, base, _ = free_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script("localStorage.setItem('cc-theme', 'dark')")
    page.goto(base + '/practice/next?filter=all')
    # Preserve real grading/identity; simulate a long explanation footprint.
    def long_explanation(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text() + '<div style="height:1200px">Synthetic explanation</div>')
    page.route('**/practice/answer', long_explanation)
    page.locator('#opt-A').check()
    page.locator('#submit-btn').scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    before = page.evaluate('scrollY')
    page.locator('#submit-btn').click()
    expect(page.locator('#skip-btn')).to_have_text('Next')
    expect(page.locator('#skip-btn')).to_be_focused()
    page.wait_for_timeout(400)
    assert abs(page.evaluate('scrollY') - before) < 1


@pytest.mark.parametrize('storage', ['empty', 'blocked'])
def test_early_theme_follows_system_without_saved_preference(free_browser, storage):
    page, base, _ = free_browser
    page.emulate_media(color_scheme='dark')
    if storage == 'blocked':
        page.add_init_script("Object.defineProperty(window, 'localStorage', {get() { throw new Error('Storage unavailable'); }});")
    page.route('**/static/menu.js*', lambda route: route.fulfill(body=''))
    page.goto(base + '/practice')
    expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
    expect(page.locator('html')).to_have_css('color-scheme', 'dark')


@pytest.mark.parametrize('width', [390, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_start_submit_next_and_navigation(free_browser, width, theme, tmp_path):
    page, base, _ = free_browser
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script(f"localStorage.setItem('cc-theme', '{theme}')")
    page.goto(base + '/practice')
    page.get_by_role('button', name='Start Practice').click()
    expect(page.locator('#qform')).to_be_visible()
    expect(page.locator('html')).to_have_attribute('data-theme', theme)
    qid = page.locator('.qcard').get_attribute('data-qid')
    page.locator('#opt-A').check()
    page.locator('#submit-btn').click()
    expect(page.locator('#skip-btn')).to_have_text('Next')
    page.locator('#skip-btn').click()
    expect(page.locator('.qcard')).not_to_have_attribute('data-qid', qid)
    expect(page.locator('#submit-btn')).to_be_disabled()
    expect(page.locator('#skip-btn')).to_have_text('Skip')
    expect(page.locator('html')).to_have_attribute('data-theme', theme)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    if width < 481:
        page.locator('#sn-open').click()
        expect(page.locator('#sidenav')).to_have_class('sidenav open')
        expect(page.locator('.sn-label').first).to_have_css('max-width', 'none')
        page.keyboard.press('Escape')
        expect(page.locator('#sn-open')).to_have_attribute('aria-expanded', 'false')
    else:
        page.locator('.sidenav-link').first.hover()
        expect(page.locator('#sidenav')).to_have_css('width', '250px')
        page.locator('.sidenav-link').first.click()
        expect(page.locator('#sidenav')).to_have_class('sidenav pinned')
        page.wait_for_load_state('load')
        # Establish pointer entry in the NEW document before testing mouseleave.
        page.locator('.sidenav-link').first.hover()
        page.mouse.move(width - 10, 200)
        expect(page.locator('#sidenav')).to_have_css('width', '66px')
    page.screenshot(path=str(tmp_path / f'shell-{theme}-{width}.png'))
    assert not errors
