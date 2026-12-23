"""Real Chromium interactions against an isolated temporary Flask database."""
import os
import re
import threading
import time

import pytest
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server
import db as db_mod

from test_mock_review import setup_exam


@pytest.fixture
def exam_browser(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    # Test-client authentication is used only for disposable fixture profiles.
    server = make_server('127.0.0.1', 0, client.application, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    with sync_playwright() as playwright:
        from pathlib import Path
        bundled = '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'
        executable = os.environ.get('CLICKCERT_TEST_CHROMIUM') or (
            bundled if Path(bundled).exists() else playwright.chromium.executable_path)
        browser = playwright.chromium.launch(headless=True, executable_path=executable,
            args=['--no-sandbox'])
        context = browser.new_context(viewport={'width': 1280, 'height': 900})
        context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value, 'url': base}])
        page = context.new_page()
        # Fonts/analytics are not required to exercise the local app.
        page.route('https://**/*', lambda route: route.abort())
        page.goto(f'{base}/mock/{aid}')
        yield page, client, aid, qids, token, base
        context.close()
        browser.close()
    server.shutdown()
    thread.join(timeout=5)


def test_exactly_one_question_and_explicit_navigation(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    expect(page.locator('.qblock:visible')).to_have_count(1)
    expect(page.locator('#q1')).to_be_visible()
    expect(page.locator('#previous-question')).to_be_disabled()
    page.locator('#q1-A').check()
    expect(page.locator('#q1')).to_be_visible()  # selection never advances
    page.locator('#next-question').click()
    expect(page.locator('#q2')).to_be_visible()
    page.locator('#next-question').click()  # unanswered skip is permitted
    expect(page.locator('#q3')).to_be_visible()
    page.locator('#previous-question').click()
    expect(page.locator('#q2')).to_be_visible()
    page.locator('#qnav-1').click()
    expect(page.locator('#q1-A')).to_be_checked()
    expect(page.locator('.qblock:visible')).to_have_count(1)
    expect(page.locator('#qnav-1')).to_have_attribute('aria-current', 'step')
    expect(page.locator('#answered-count')).to_have_text('1 of 75 answered')
    page.locator('#qnav-75').click()
    expect(page.locator('#next-question')).to_be_disabled()
    expect(page.locator('#q75')).to_be_visible()


def test_review_flags_navigation_refresh_and_cancel(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#qnav-1 .nav-flag')).to_be_visible()
    expect(page.locator('#answered-count')).to_have_text('0 of 75 answered')
    page.locator('#next-question').click()
    page.locator('#next-flagged').click()
    expect(page.locator('#q1')).to_be_visible()
    with page.expect_response('**/answer'):
        page.locator('#q1-A').check()
    with page.expect_response('**/answer'):
        page.locator('#q1-D').check()
    page.reload()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#q1-D')).to_be_checked()
    for state in ('current', 'answered', 'flagged'):
        expect(page.locator('#qnav-1')).to_have_class(re.compile(r'.*\b' + state + r'\b.*'))
    page.locator('#submit-exam-btn').click()
    expect(page.locator('#submit-confirm-modal')).to_be_visible()
    page.locator('#submit-confirm-cancel').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'false')
    expect(page.locator('#qnav-1 .nav-flag')).to_be_hidden()
    expect(page.locator('#next-flagged')).to_be_disabled()


@pytest.mark.parametrize('width', [1280, 390])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_flag_color_states_and_responsive_navigator(exam_browser, width, theme):
    page, client, aid, qids, token, base = exam_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    if width < 860:
        expect(page.locator('#qnav')).to_be_hidden()
        page.locator('#qnav-toggle').click()
        expect(page.locator('#qnav-toggle')).to_have_attribute('aria-expanded', 'true')
    else:
        expect(page.locator('#qnav')).to_be_visible()
        nav = page.locator('#qnav').bounding_box()
        question = page.locator('.mock-main').bounding_box()
        assert nav['x'] > question['x'] + question['width']
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    tokens = page.evaluate('''() => {
      const probe = document.createElement('span');
      document.querySelector('.mock-exam').append(probe);
      const colors = {};
      for (const token of ['accent', 'accent-dark', 'accent-soft', 'card', 'hairline']) {
        probe.style.color = `var(--${token})`;
        colors[token] = getComputedStyle(probe).color;
      }
      probe.remove();
      return colors;
    }''')
    assert tokens['accent'] == ('rgb(79, 70, 229)' if theme == 'light' else 'rgb(139, 131, 247)')
    assert tokens['accent-dark'] == ('rgb(63, 58, 196)' if theme == 'light' else 'rgb(165, 160, 251)')
    assert page.locator('#flag-review').evaluate('(el) => getComputedStyle(el).backgroundColor') == tokens['accent-soft']
    assert page.locator('#flag-review').evaluate('(el) => getComputedStyle(el).color') == tokens['accent-dark']
    assert page.locator('#flag-review').evaluate('(el) => getComputedStyle(el).borderTopColor') == tokens['accent']
    assert page.locator('.flag-legend .flag-icon').evaluate('(el) => getComputedStyle(el).color') == tokens['accent-dark']
    for selected in (False, True):
        if selected:
            page.locator('#q1-B').check()
        expect(page.locator('#qnav-1 .nav-flag')).to_be_visible()
        marker = page.locator('#qnav-1 .nav-flag')
        assert marker.evaluate('(el) => getComputedStyle(el).backgroundColor') == tokens['card']
        assert marker.evaluate('(el) => getComputedStyle(el).color') == tokens['accent-dark']
        assert marker.evaluate('(el) => getComputedStyle(el).fill') == tokens['accent-dark']
        assert marker.evaluate('(el) => getComputedStyle(el).boxShadow') == tokens['hairline'] + ' 0px 0px 0px 1px'
        assert page.locator('#qnav-1').evaluate('(el) => getComputedStyle(el).outlineStyle') == 'solid'
        page.locator('#next-question').click()
        expect(page.locator('#qnav-1 .nav-flag')).to_be_visible()
        page.locator('#previous-question').click()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('mutation', ['answer', 'flag'])
def test_submit_waits_for_pending_save_and_reconciles_hidden_answers(exam_browser, mutation):
    page, client, aid, qids, token, base = exam_browser
    # Stall one response in the actual browser, without replacing server data.
    page.evaluate('''(mutation) => {
      const realFetch = window.fetch;
      window.fetch = (url, options) => {
        if (String(url).endsWith('/' + mutation)) {
          return new Promise(resolve => { window.releaseAnswer = () => resolve(realFetch(url, options)); });
        }
        return realFetch(url, options);
      };
    }''', mutation)
    if mutation == 'answer':
        page.locator('#q1-A').check()
    else:
        page.locator('#flag-review').click()
    page.locator('#next-question').click()
    page.locator('#submit-exam-btn').click()
    page.locator('#submit-confirm-go').click()
    # Submission must not race the stalled save; radio values remain intact.
    page.wait_for_timeout(250)
    assert '/results/' not in page.url
    expect(page.locator('#q2-D')).to_be_disabled()
    expect(page.locator('#submit-exam-btn')).to_be_disabled()
    page.evaluate('window.releaseAnswer()')
    page.wait_for_url('**/results/*')
    with db_mod.connect() as conn:
        assert conn.execute('SELECT answered FROM attempts WHERE id=?', (aid,)).fetchone()[0] == (1 if mutation == 'answer' else 0)
        assert conn.execute('SELECT selected FROM attempt_items WHERE attempt_id=? AND qid=?', (aid, qids[0])).fetchone()[0] == ('A' if mutation == 'answer' else None)
        assert conn.execute('SELECT COUNT(*) FROM attempt_review_flags WHERE attempt_id=?', (aid,)).fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['network', 'http'])
def test_failed_submit_retains_exam_selections_and_flags_for_retry(exam_browser, failure):
    page, client, aid, qids, token, base = exam_browser
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    with page.expect_response('**/answer'):
        page.locator('#q1-D').check()
    page.route('**/submit', lambda route: route.abort() if failure == 'network' else route.fulfill(status=503, body='Unavailable'))
    page.locator('#submit-exam-btn').click()
    page.locator('#submit-confirm-go').click()
    expect(page.locator('#submit-error')).to_be_visible()
    assert page.url == f'{base}/mock/{aid}'
    expect(page.locator('#q1-D')).to_be_checked()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#submit-exam-btn')).to_be_enabled()
    page.unroute('**/submit')
    page.locator('#submit-exam-btn').click()
    page.locator('#submit-confirm-go').click()
    page.wait_for_url('**/results/*')
    with db_mod.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM attempt_review_flags WHERE attempt_id=?', (aid,)).fetchone()[0] == 0
    assert page.locator('.nav-flag').count() == 0


def test_rapid_answer_changes_save_in_selection_order(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.evaluate('''() => {
      const realFetch = window.fetch;
      window.answerCalls = 0;
      window.fetch = (url, options) => {
        if (String(url).endsWith('/answer')) {
          window.answerCalls++;
          if (window.answerCalls === 1) return new Promise(resolve => {
            window.releaseAnswer = () => resolve(realFetch(url, options));
          });
        }
        return realFetch(url, options);
      };
    }''')
    page.locator('#q1-A').check()
    page.locator('#q1-D').check()
    assert page.evaluate('window.answerCalls') == 1
    with page.expect_response('**/answer'):
        page.evaluate('window.releaseAnswer()')
    page.wait_for_function('window.answerCalls === 2')
    expect(page.locator('#q1-D')).to_be_checked()
    # Poll real persistence; responses may resolve before the browser processes them.
    page.wait_for_timeout(150)
    with db_mod.connect() as conn:
        assert conn.execute('SELECT selected FROM attempt_items WHERE attempt_id=? AND qid=?', (aid, qids[0])).fetchone()[0] == 'D'


def test_deadline_freezes_exam_closes_confirm_and_cleans_flags(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    with page.expect_response('**/answer'):
        page.locator('#q1-C').check()
    page.locator('#submit-exam-btn').click()
    expect(page.locator('#submit-confirm-modal')).to_be_visible()
    page.evaluate('''() => {
      const realFetch = window.fetch;
      window.fetch = (url, options) => String(url).endsWith('/submit')
        ? new Promise(resolve => { window.releaseSubmit = () => resolve(realFetch(url, options)); })
        : realFetch(url, options);
      Date.now = () => Number(document.getElementById('timer').dataset.deadline) * 1000 + 1;
    }''')
    with db_mod.connect() as conn:
        conn.execute('UPDATE attempts SET deadline=? WHERE id=?', (time.time()-2, aid))
    page.wait_for_function('typeof window.releaseSubmit === "function"')
    expect(page.locator('#q1-A')).to_be_disabled()
    expect(page.locator('#submit-confirm-modal')).to_be_hidden()
    page.evaluate('window.releaseSubmit()')
    page.wait_for_url('**/results/*')
    with db_mod.connect() as conn:
        row = conn.execute('SELECT status, answered FROM attempts WHERE id=?', (aid,)).fetchone()
        assert tuple(row) == ('completed', 1)
        assert conn.execute('SELECT COUNT(*) FROM attempt_review_flags WHERE attempt_id=?', (aid,)).fetchone()[0] == 0


def test_failed_answer_retry_works_from_hidden_question_without_losing_flag(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    page.route('**/answer', lambda route: route.abort())
    page.locator('#q1-B').check()
    page.locator('#next-question').click()
    expect(page.locator('#save-banner')).to_be_visible()
    expect(page.locator('#qnav-1 .nav-flag')).to_be_visible()
    page.unroute('**/answer')
    with page.expect_response('**/answer'):
        page.get_by_role('button', name='Retry save', exact=True).click()
    expect(page.locator('#save-banner')).to_be_hidden()
    page.reload()
    expect(page.locator('#q1-B')).to_be_checked()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')


def test_countdown_does_not_submit_before_fractional_server_deadline(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    submissions = []
    page.route('**/submit', lambda route: (submissions.append(route.request.url), route.abort()))
    page.evaluate('''() => {
      const justBefore = Number(document.getElementById('timer').dataset.deadline) * 1000 - 500;
      Date.now = () => justBefore;
    }''')
    page.wait_for_timeout(1200)
    assert submissions == []
    expect(page.locator('#timer')).to_have_text('00:01')


@pytest.mark.parametrize('width', [320, 390, 600, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_footer_flag_shares_card_surface_and_navigation_row(exam_browser, width, theme):
    page, *_ = exam_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    flag = page.locator('#flag-review')
    assert page.locator('.question-controls #flag-review').count() == 1
    assert page.locator('.flag-row').count() == 0
    assert page.locator('.question-controls').evaluate('(el) => getComputedStyle(el).backgroundColor') == page.locator('.mock-main').evaluate('(el) => getComputedStyle(el).backgroundColor')
    expect(flag).to_have_css('color', page.locator('.mock-main').evaluate('(el) => getComputedStyle(el).color'))
    for pressed in (False, True):
        if pressed:
            flag.click()
        expect(flag).to_have_attribute('aria-pressed', str(pressed).lower())
        label = 'Flagged for review' if pressed else 'Flag for review'
        expect(flag).to_have_accessible_name(label)
        expect(flag).to_have_attribute('title', 'Remove review flag' if pressed else 'Flag this question for review')
        assert flag.inner_text() == ('Flag' if width <= 860 else label)
        boxes = [page.locator(selector).bounding_box() for selector in ('#flag-review', '#previous-question', '#next-question')]
        centers = [box['y'] + box['height'] / 2 for box in boxes]
        assert max(centers) - min(centers) <= 1
        assert boxes[0]['x'] + boxes[0]['width'] < boxes[1]['x']
        assert boxes[1]['x'] + boxes[1]['width'] < boxes[2]['x']
        row = page.locator('.question-controls').bounding_box()
        assert boxes[0]['x'] - row['x'] <= 28
        assert row['x'] + row['width'] - boxes[2]['x'] - boxes[2]['width'] <= 28
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_approved_question_card_and_hidden_choice_legend(exam_browser):
    page, *_ = exam_browser
    assert page.locator('.mock-main').evaluate('(e)=>getComputedStyle(e).borderTopStyle') == 'solid'
    assert page.locator('#q1 legend').evaluate('(e)=>e.getBoundingClientRect().width') <= 1
    assert page.locator('#qnav h2').evaluate('(e)=>getComputedStyle(e).fontFamily') == page.locator('.mock-main').evaluate('(e)=>getComputedStyle(e).fontFamily')
