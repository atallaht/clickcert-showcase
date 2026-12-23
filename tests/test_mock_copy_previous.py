"""Explicit copy removals and first-question Previous affordance."""
from playwright.sync_api import expect
from test_mock_browser import exam_browser
from test_mock_start import page_for


def test_owner_removed_start_copy_is_absent(tmp_path, monkeypatch):
    client, _ = page_for(tmp_path, monkeypatch)
    html = client.get('/mock').data.decode()
    for text in ['Timed practice · California LCSW Law &amp; Ethics', 'Watch for a save warning if your connection fails.', 'The timer has not started yet.']:
        assert text not in html
    assert 'Reloading the exam page retains' in html
    assert 'No pause.' in html


def test_previous_disabled_affordance_only_on_first_question(exam_browser):
    page, *_ = exam_browser
    previous=page.locator('#previous-question')
    expect(previous).to_be_disabled()
    assert previous.evaluate('(e)=>getComputedStyle(e).cursor') != 'pointer'
    style=previous.evaluate('(e)=>{const s=getComputedStyle(e);return [s.backgroundColor,s.borderColor,s.transform,s.boxShadow];}')
    box=previous.bounding_box();page.mouse.move(box['x']+box['width']/2,box['y']+box['height']/2)
    page.wait_for_timeout(250)
    assert previous.evaluate('(e)=>{const s=getComputedStyle(e);return [s.backgroundColor,s.borderColor,s.transform,s.boxShadow];}') == style
    page.locator('#next-question').click()
    expect(previous).to_be_enabled()
    page.locator('#qnav-75').click()
    expect(previous).to_be_enabled()
    page.locator('#qnav-1').click()
    expect(previous).to_be_disabled()
    assert 'Next may leave a question unanswered.' not in page.locator('.mock-main').inner_text()
