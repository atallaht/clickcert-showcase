"""Landing demo motion and mobile button affordances in real Chromium."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright, expect

from test_app import _mk_app


@pytest.fixture
def landing_page(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    with sync_playwright() as pw:
        bundled = '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'
        executable = os.environ.get('CLICKCERT_TEST_CHROMIUM') or (bundled if Path(bundled).exists() else pw.chromium.executable_path)
        browser = pw.chromium.launch(headless=True, executable_path=executable, args=['--no-sandbox'])
        try:
            page = browser.new_page(viewport={'width': 1280, 'height': 900})
            def route_request(route):
                url = urlsplit(route.request.url)
                if url.hostname != 'landing.test':
                    route.fulfill(status=200, body='')
                    return
                response = client.get(url.path)
                route.fulfill(status=response.status_code, body=response.data,
                              headers={'Content-Type': response.content_type})
            page.route('**/*', route_request)
            yield page
        finally:
            browser.close()


def prepare_demo(page, width, motion='no-preference'):
    page.set_viewport_size({'width': width, 'height': 900})
    page.emulate_media(color_scheme='dark', reduced_motion=motion)
    page.goto('http://landing.test/')
    page.evaluate("document.querySelectorAll('.reveal').forEach(e => e.classList.add('in'))")
    page.locator('#demo-choice-A').check()
    page.locator('#demo-submit').click()
    expect(page.locator('#demo-feedback')).not_to_be_visible()


def measure_switch(page, button):
    # Sample before the handler and on every rendered frame, including endpoints.
    page.evaluate('''id => {
      const trigger = document.getElementById(id);
      trigger.addEventListener('click', () => {
        window.demoFrames = [];
        const start = performance.now();
        function sample() {
          const card = document.getElementById('landing-demo').getBoundingClientRect();
          const hero = document.querySelector('.hero-inner').getBoundingClientRect();
          demoFrames.push([card.width, card.height, hero.height, card.x]);
        }
        sample();
        function frame(now) {
          sample();
          if (now - start < 500) requestAnimationFrame(frame);
          else window.demoSamplingDone = true;
        }
        window.demoSamplingDone = false;
        requestAnimationFrame(frame);
      }, {capture: true, once: true});
    }''', button)
    page.locator('#' + button).click()
    page.wait_for_function('window.demoSamplingDone')
    return page.evaluate('demoFrames')


def assert_interpolated(frames):
    assert len(frames) >= 5
    changes = [abs(frames[-1][axis] - frames[0][axis]) for axis in range(3)]
    axis = max(range(3), key=lambda i: changes[i])
    assert changes[axis] > 20, 'The expanded and overview layouts must differ'
    low, high = sorted((frames[0][axis], frames[-1][axis]))
    assert any(low + 2 < frame[axis] < high - 2 for frame in frames[1:-1]), 'Layout snapped instead of transitioning'
    assert max(abs(b[axis] - a[axis]) for a, b in zip(frames, frames[1:])) < changes[axis] * .8
    left, right = sorted((frames[0][3], frames[-1][3]))
    assert all(left - 2 <= frame[3] <= right + 2 for frame in frames), 'Card snapped sideways outside its start/end bounds'


@pytest.mark.parametrize('width', [390, 880, 881, 1280])
def test_demo_expands_and_returns_smoothly(landing_page, width):
    page = landing_page
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    prepare_demo(page, width)
    assert_interpolated(measure_switch(page, 'demo-read'))
    expect(page.locator('#demo-feedback')).to_be_visible()
    expect(page.locator('#demo-explanation-title')).to_be_focused()
    assert page.locator('.hero-copy').is_visible() == (width <= 880)
    assert_interpolated(measure_switch(page, 'demo-overview'))
    expect(page.locator('#demo-read')).to_be_focused()
    expect(page.locator('.hero-copy')).to_be_visible()
    expect(page.locator('#demo-choice-A')).to_be_checked()
    expect(page.locator('#demo-feedback')).not_to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors


@pytest.mark.parametrize('width', [390, 1280])
def test_demo_reduced_motion_and_reset(landing_page, width):
    page = landing_page
    prepare_demo(page, width, 'reduce')
    page.locator('#demo-read').click()
    expect(page.locator('#demo-feedback')).to_be_visible()
    assert page.locator('#landing-demo').evaluate('e => e.getAnimations().length') == 0
    page.locator('#demo-overview').click()
    expect(page.locator('#demo-read')).to_be_focused()
    assert page.locator('#landing-demo').evaluate('e => e.getAnimations().length') == 0
    page.locator('#demo-reset').click()
    expect(page.locator('#demo-submit')).to_be_disabled()
    assert page.locator('input[name="demo-choice"]:checked').count() == 0


@pytest.mark.parametrize('width', [320, 390, 880])
def test_mobile_review_has_button_affordance(landing_page, width, tmp_path):
    page = landing_page
    prepare_demo(page, width)
    page.locator('#demo-read').click()
    review = page.locator('#demo-review')
    for label in ('Review question', 'Back to explanation'):
        expect(review).to_have_text(label)
        style = review.evaluate('''e => { const s = getComputedStyle(e); return {
          border: s.borderTopStyle, borderWidth: parseFloat(s.borderTopWidth),
          decoration: s.textDecorationLine, radius: parseFloat(s.borderRadius),
          height: e.getBoundingClientRect().height, padding: parseFloat(s.paddingLeft)
        }; }''')
        assert style['border'] == 'solid' and style['borderWidth'] >= 1
        assert style['decoration'] == 'none' and style['radius'] > 0
        assert style['height'] >= 44 and style['padding'] >= 10
        page.keyboard.press('Tab')
        review.focus()
        assert review.evaluate('e => getComputedStyle(e).outlineStyle') != 'none'
        page.keyboard.press('Enter')
    expect(page.locator('#demo-feedback')).to_be_visible()
    expect(page.locator('#demo-explanation-title')).to_be_focused()
    # Capture only controls, not bank content or the answer.
    page.locator('.demo-actions').screenshot(path=str(tmp_path / f'demo-buttons-{width}.png'))


@pytest.mark.parametrize('action', ['reset', 'overview', 'review', 'resize'])
def test_demo_interrupted_transition_keeps_current_state(landing_page, action):
    page = landing_page
    prepare_demo(page, 390)
    page.evaluate('''() => {
      window.lateScrolls = 0;
      Element.prototype.scrollIntoView = function () { window.lateScrolls += 1; };
      document.getElementById('demo-read').click();
    }''')
    if action == 'resize':
        page.set_viewport_size({'width': 1280, 'height': 900})
    else:
        # Deliberately interrupt before Playwright's stability wait can settle it.
        page.evaluate("id => document.getElementById(id).click()", 'demo-' + action)
    page.wait_for_timeout(350)
    assert page.locator('#landing-demo').evaluate('e => e.getAnimations().length') == 0
    assert page.locator('#landing-demo').evaluate('e => e.style.overflow') == ''
    assert page.evaluate('lateScrolls') == 0
    if action == 'reset':
        expect(page.locator('#demo-choice-A')).to_be_focused()
        expect(page.locator('#demo-submit')).to_be_disabled()
    elif action == 'overview':
        expect(page.locator('#demo-read')).to_be_focused()
        expect(page.locator('#demo-feedback')).not_to_be_visible()
    elif action == 'review':
        expect(page.locator('#demo-context')).to_be_visible()
        expect(page.locator('#demo-feedback')).not_to_be_visible()
    else:
        expect(page.locator('#demo-feedback')).to_be_visible()
        expect(page.locator('.hero-copy')).not_to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_demo_without_animation_api_still_works(landing_page):
    page = landing_page
    page.add_init_script('Element.prototype.animate = undefined')
    prepare_demo(page, 390)
    page.locator('#demo-read').click()
    expect(page.locator('#demo-feedback')).to_be_visible()
    page.locator('#demo-overview').click()
    expect(page.locator('#demo-read')).to_be_focused()
