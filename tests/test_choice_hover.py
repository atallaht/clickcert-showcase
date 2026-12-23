"""Responsive choice hover on the actual practice and mock-exam pages."""
import pytest
from playwright.sync_api import expect

from test_free_tier_browser import free_browser
from test_mock_browser import exam_browser


@pytest.mark.parametrize('surface', ['practice', 'mock'])
@pytest.mark.parametrize('width', [390, 480, 481, 768, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_choice_hover_is_desktop_only(request, surface, width, theme):
    fixture = request.getfixturevalue('free_browser' if surface == 'practice' else 'exam_browser')
    page = fixture[0]
    page.set_viewport_size({'width': width, 'height': 900})
    if surface == 'practice':
        page.goto(fixture[1] + '/practice/next?filter=all')
    page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
    choice = page.locator('.choice:visible').first
    page.mouse.move(width - 1, 0)
    expect(choice).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
    choice.hover()
    # Force :hover even at phone widths: a sticky synthetic hover must be inert.
    assert choice.evaluate('(el) => el.matches(":hover")')
    paper = 'rgb(251, 251, 249)' if theme == 'light' else 'rgb(21, 22, 27)'
    expect(choice).to_have_css('background-color', paper if width > 480 else 'rgba(0, 0, 0, 0)')
    radio = choice.locator('input[type=radio]')
    radio.check()
    expect(radio).to_be_checked()
    if surface == 'mock':
        expect(choice).to_have_css('background-color', 'rgb(236, 234, 253)' if theme == 'light' else 'rgba(139, 131, 247, 0.16)')
    else:
        page.locator('#submit-btn').click()
        expect(page.locator('#skip-btn')).to_have_text('Next')
        for state, token in [('choice-correct', '--ok-bg'), ('choice-wrong', '--bad-bg')]:
            for row in page.locator('.choice-has-result.' + state).all():
                expected = row.evaluate('''(el, token) => {
                    const probe = document.createElement('span');
                    probe.style.backgroundColor = `var(${token})`;
                    el.append(probe);
                    const color = getComputedStyle(probe).backgroundColor;
                    probe.remove();
                    return color;
                }''', token)
                row.hover()
                expect(row).to_have_css('background-color', expected)
