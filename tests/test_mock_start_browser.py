"""Browser acceptance for the learner-oriented mock start briefing."""
import pytest
from playwright.sync_api import expect
from test_mock_browser import exam_browser


@pytest.mark.parametrize('width', [320, 390, 768, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_start_briefing_responsive_disclosure_and_safe_start(exam_browser, width, theme):
    page, client, aid, qids, token, base = exam_browser
    page.set_viewport_size({'width': width, 'height': 950})
    page.goto(base + '/mock')
    page.mouse.move(width - 4, 900)
    page.evaluate('(theme)=>document.documentElement.dataset.theme=theme', theme)
    expect(page.get_by_role('heading', name='Practice under exam conditions')).to_be_visible()
    expect(page.get_by_role('button', name='Start Mock Exam', exact=True)).to_be_visible()
    expect(page.locator('#mock-topics')).not_to_have_attribute('open', '')
    expect(page.locator('#mock-scoring')).not_to_have_attribute('open', '')
    expect(page.locator('#mock-topics .mock-topic-list').first).to_be_hidden()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.get_by_text('What topics are included?', exact=True).click()
    expect(page.locator('#mock-topics .mock-topic-list')).to_have_count(2)
    expect(page.locator('#mock-topics li')).to_have_count(6)
    expect(page.locator('#mock-topics')).to_contain_text('Consent, Confidentiality, and Privilege')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.get_by_text('How the practice score works', exact=True).click()
    expect(page.locator('#mock-scoring')).to_contain_text('No pass/fail threshold is shown')
    page.get_by_role('button', name='Start Mock Exam', exact=True).click()
    page.wait_for_url('**/mock/*')
    expect(page.locator('.qblock:visible')).to_have_count(1)
    expect(page.locator('#timer')).to_be_visible()


def test_shorter_session_link_opens_existing_practice_route(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    page.goto(base + '/mock')
    page.get_by_role('link', name='Practice at your own pace →', exact=True).click()
    page.wait_for_url('**/practice')
    assert page.url == base + '/practice'
