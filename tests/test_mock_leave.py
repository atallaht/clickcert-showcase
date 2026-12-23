"""Clicked navigation must not abandon a live exam without confirmation."""
import time

import pytest

import db as db_mod
from playwright.sync_api import expect
from test_mock_browser import exam_browser


def status(aid):
    with db_mod.connect() as conn:
        return conn.execute('SELECT status FROM attempts WHERE id=?', (aid,)).fetchone()[0]


def test_cancel_leave_preserves_exact_exam_and_server_state(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    with page.expect_response('**/answer'):
        page.locator('#q1-D').check()
    page.locator('#flag-review').click()
    expect(page.locator('#flag-review')).to_have_attribute('aria-pressed', 'true')
    page.locator('#next-question').click()
    link = page.locator('.sidenav a[href="/practice"]')
    link.click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    expect(page.get_by_role('dialog', name='Leave this exam?')).to_be_visible()
    expect(page.locator('#leave-confirm-cancel')).to_be_focused()
    go = page.locator('#leave-confirm-go')
    # Owner-directed destructive styling: solid #F90101 fill, white text, both themes.
    assert go.evaluate('el => getComputedStyle(el).backgroundColor') == 'rgb(249, 1, 1)'
    assert go.evaluate('el => getComputedStyle(el).color') == 'rgb(255, 255, 255)'
    page.evaluate('document.documentElement.setAttribute("data-theme", "dark")')
    assert go.evaluate('el => getComputedStyle(el).backgroundColor') == 'rgb(249, 1, 1)'
    assert go.evaluate('el => getComputedStyle(el).color') == 'rgb(255, 255, 255)'
    page.evaluate('document.documentElement.setAttribute("data-theme", "light")')
    page.keyboard.press('Shift+Tab')
    expect(page.locator('#leave-confirm-go')).to_be_focused()
    page.keyboard.press('Tab')
    expect(page.locator('#leave-confirm-cancel')).to_be_focused()
    page.locator('#leave-confirm-cancel').click()
    expect(link).to_be_focused()
    assert page.url == f'{base}/mock/{aid}'
    expect(page.locator('#q2')).to_be_visible()
    expect(page.locator('#q1-D')).to_be_checked()
    assert status(aid) == 'in_progress'
    with db_mod.connect() as conn:
        assert conn.execute('SELECT selected FROM attempt_items WHERE attempt_id=? AND qid=?', (aid, qids[0])).fetchone()[0] == 'D'
        assert conn.execute('SELECT qid FROM attempt_review_flags WHERE attempt_id=?', (aid,)).fetchone()[0] == qids[0]
    link.click()
    page.locator('#leave-confirm-go').click()
    page.wait_for_url('**/practice')
    assert status(aid) == 'abandoned'


def test_logout_requires_confirmation_and_preserves_post_csrf(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    button = page.locator('form[action="/logout"] button')
    button.click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    page.locator('#leave-confirm-cancel').click()
    assert status(aid) == 'in_progress'
    assert page.url == f'{base}/mock/{aid}'
    button.click()
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url == f'{base}/logout') as response:
        page.locator('#leave-confirm-go').click()
    assert response.value.status == 302
    page.wait_for_url('**/login')
    assert status(aid) == 'abandoned'


def test_confirmed_leave_rechecks_deadline_before_countdown_tick(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.evaluate('''() => {
      // Pause intervals only in this disposable browser, leaving expired stale.
      const lastInterval = setInterval(() => {}, 1000);
      for (let id = 1; id <= lastInterval; id++) clearInterval(id);
      const realFetch = window.fetch;
      window.fetch = (url, options) => String(url).endsWith('/submit')
        ? new Promise(resolve => { window.releaseSubmit = () => resolve(realFetch(url, options)); })
        : realFetch(url, options);
    }''')
    page.locator('.brand').click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    page.evaluate('''() => {
      const deadline = Number(document.getElementById('timer').dataset.deadline) * 1000;
      Date.now = () => deadline + 1;
    }''')
    with db_mod.connect() as conn:
        conn.execute('UPDATE attempts SET deadline=? WHERE id=?', (time.time()-2, aid))
    page.locator('#leave-confirm-go').click()
    expect(page).to_have_url(f'{base}/mock/{aid}')
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    page.wait_for_function('typeof window.releaseSubmit === "function"')
    # A stale confirmation must not retain or execute the departure intent.
    page.locator('#leave-confirm-go').dispatch_event('click')
    assert page.url == f'{base}/mock/{aid}'
    assert status(aid) == 'in_progress'
    page.evaluate('window.releaseSubmit()')
    page.wait_for_url('**/results/*')
    assert status(aid) == 'completed'


def test_deadline_clears_leave_intent_and_still_submits(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.locator('.brand').click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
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
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    page.locator('#leave-confirm-go').dispatch_event('click')
    assert page.url == f'{base}/mock/{aid}'
    page.evaluate('window.releaseSubmit()')
    page.wait_for_url('**/results/*')
    assert status(aid) == 'completed'


@pytest.mark.parametrize('width', [390, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_leave_dialog_uses_exam_theme_without_overflow(exam_browser, width, theme):
    page, *_ = exam_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    page.locator('.brand').click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    dialog = page.locator('.leave-modal')
    assert dialog.evaluate('(e) => getComputedStyle(e).backgroundColor') == page.locator('.mock-main').evaluate('(e) => getComputedStyle(e).backgroundColor')
    box = dialog.bounding_box()
    assert box['x'] >= 0 and box['x'] + box['width'] <= width
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('selector', ['.brand', '.site-footer a[href="/terms"]', '.site-footer a[href="/privacy"]', '.sidenav a[href="/options"]', '.sidenav a[href="/mock"]'])
@pytest.mark.parametrize('dismiss', ['escape', 'backdrop'])
def test_shell_destinations_restore_focus_and_keep_attempt_active(exam_browser, selector, dismiss):
    page, client, aid, qids, token, base = exam_browser
    link = page.locator(selector)
    destination = link.get_attribute('href')
    link.click()
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    if dismiss == 'escape':
        page.keyboard.press('Escape')
    else:
        page.locator('#leave-confirm-modal').click(position={'x': 5, 'y': 5})
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    expect(link).to_be_focused()
    assert page.url == f'{base}/mock/{aid}'
    assert status(aid) == 'in_progress'
    link.click()
    page.locator('#leave-confirm-go').click()
    page.wait_for_url(base + destination)
    # Preserve existing route semantics: legal/settings pages do not currently
    # call mark_stale_attempt; home and mock home do. The guard must not add it.
    assert status(aid) == ('in_progress' if destination in ('/terms', '/privacy', '/options') else 'abandoned')


@pytest.mark.parametrize('gesture', ['control', 'middle', 'target'])
def test_new_tab_app_links_are_guarded(exam_browser, gesture):
    page, client, aid, qids, token, base = exam_browser
    link = page.locator('.brand')
    if gesture == 'target':
        link.evaluate('(el) => el.target = "_blank"')
    link.click(button='middle' if gesture == 'middle' else 'left', modifiers=['Control'] if gesture == 'control' else [])
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    assert len(page.context.pages) == 1
    assert status(aid) == 'in_progress'
    page.locator('#leave-confirm-cancel').click()
    assert len(page.context.pages) == 1
    link.click(button='middle' if gesture == 'middle' else 'left', modifiers=['Control'] if gesture == 'control' else [])
    with page.expect_popup() as popup:
        page.locator('#leave-confirm-go').click()
    popup.value.wait_for_url('**/app')
    assert status(aid) == 'abandoned'


def test_navigation_during_pending_submission_cannot_bypass_warning(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.evaluate('''() => {
      const original = window.fetch;
      window.fetch = (url, options) => String(url).endsWith('/answer')
        ? new Promise(resolve => { window.releaseSave = () => resolve(original(url, options)); })
        : original(url, options);
    }''')
    page.locator('#q1-B').check()
    page.locator('#submit-exam-btn').click()
    page.locator('#submit-confirm-go').click()
    page.locator('.brand').click()
    assert page.url == f'{base}/mock/{aid}'
    expect(page.locator('#leave-confirm-modal')).to_be_visible()
    expect(page.locator('#leave-confirm-go')).to_be_disabled()
    expect(page.locator('#leave-confirm-msg')).to_contain_text('being submitted')
    page.evaluate('window.releaseSave()')
    page.wait_for_url('**/results/*')
    assert status(aid) == 'completed'


def test_in_exam_controls_do_not_trigger_leave_warning(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    for selector in ['#next-question', '#previous-question', '#qnav-3', '#flag-review', '#next-flagged', '#theme-toggle', '#about-btn']:
        page.locator(selector).click()
        expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    page.locator('#about-close').click()
    page.locator('#submit-exam-btn').click()
    expect(page.locator('#submit-confirm-modal')).to_be_visible()
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    page.locator('#submit-confirm-cancel').click()
    page.set_viewport_size({'width': 390, 'height': 900})
    page.locator('#qnav-toggle').click()
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    page.reload()
    expect(page.locator('#leave-confirm-modal')).to_be_hidden()
    assert status(aid) == 'in_progress'
