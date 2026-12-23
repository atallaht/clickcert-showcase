"""Concise About modal (v1.5.3) — pinned copy inside the #about-modal block.

Owner-dictated v1.5.3 copy: a short user-facing front door (what ClickCert is,
how the practice/mock/progress surfaces work, where the content comes from,
privacy/terms/contact links, dynamic version line). The retired long-form
prose — private/local-only claims, audit/verified guarantees, fixed bank
counts, password and settings walkthroughs — must stay out of the modal; the
Mock Exam instruction page keeps its own operational rules
(tests/test_mock_unseen.py pins those separately, unchanged).

Every content assertion isolates the #about-modal block: page-wide checks
would trip on the out-of-scope site footer, which continues to say "Local
study aid" and is deliberately not touched by this feature.
"""
import html as html_lib
import re

import app as app_mod
from test_app import _mk_app, _signup


# --------------------------------------------------------------- helpers

def _about_block(html):
    """Isolate the rendered #about-modal backdrop block (signed-in shell)."""
    marker = html.index('id="about-modal"')
    start = html.rfind('<div', 0, marker)
    end = html.index('<div class="sn-shell')
    return html[start:end]


def _visible_text(fragment):
    """Rendered visible text: entities resolved, tags dropped, spaces folded.
    Punctuation-hugging inline tags (`exam</strong>.`) collapse back and
    &rsquo; normalizes to the ASCII apostrophe the dictation uses."""
    text = html_lib.unescape(fragment)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+([.,;:!?])', r'\1', text)
    return re.sub(r'\s+', ' ', text).replace('\u2019', "'").strip()


def _signed_in_about(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/app').data.decode()
    return html, _about_block(html)


RETIRED_ABOUT_STRINGS = (
    # Stale product name
    'About LCSW Prep',
    # Private / local-only / telemetry claims (no longer promised in-modal)
    'private study aid',
    'runs entirely on your own machine',
    'No telemetry, no external services',
    'never sold or shared',
    "don't distribute",
    # Audit / verified guarantees and fixed bank counts (incl. the wrong split)
    'audited',
    'verification excerpt',
    '227 verified questions',
    '100 Law',
    '127 Ethics',
    'official sample questions',
    # Password instructions and settings walkthrough
    'at least 8 characters',
    'reset practice history',
    'delete everything',
    'Sign in:',
    # Long operational mock rules (live on the Mock instruction page instead)
    'Older unanswered views',
    'shuffled order',
    "timer lives on the server",
    'Leaving before you submit',
    'Unanswered questions count as incorrect',
    'no recorded display',
    'least recently',
    # Duplicated privacy prose (modal links out instead)
    'Your answers and history stay',
    'Please don',
)


# --------------------------------------------------------------- skeleton

def test_modal_preserves_dialog_skeleton_and_ids(tmp_path, monkeypatch):
    """Existing DOM contract: IDs, trigger hooks and dialog semantics stay."""
    html, block = _signed_in_about(tmp_path, monkeypatch)
    assert 'id="about-modal"' in block
    assert '<h2 id="about-title">About ClickCert</h2>' in block
    assert 'aria-labelledby="about-title"' in block
    assert 'aria-modal="true"' in block
    assert 'role="dialog"' in block
    assert re.search(r'id="about-close"[^>]*aria-label="Close"', block)


def test_modal_block_lives_only_in_base_shell(tmp_path, monkeypatch):
    """The modal markup must stay inside base.html (app shell), untouched
    elsewhere: exactly one #about-modal per rendered /app page."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/app').data.decode()
    assert html.count('id="about-modal"') == 1


# --------------------------------------------------------------- dictated copy

def test_title_intro_and_headings_match_dictated_copy(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    assert 'About ClickCert' in text
    assert ('ClickCert is an independent online study aid for the '
            'California LCSW Law & Ethics exam.') in text
    assert 'Study with ClickCert' in text
    assert 'About the content' in text


def test_study_bullets_match_dictated_copy(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    for phrase in (
        'Answer one question at a time and review its explanation.',
        'Choose All topics, Law, Ethics, or a specific section',
        'equally eligible questions appear in random order',
        'Take a 75-question, 90-minute exam with the exam outline\'s '
        'section distribution.',
        'Unseen-first selection prioritizes questions you have not seen '
        'when available.',
        'Review your results after submitting.',
        'Use your dashboard, Analytics, and Exam History to review your '
        'recorded performance and plan what to study next.',
    ):
        assert phrase in text, phrase


def test_content_section_keeps_citation_statement(tmp_path, monkeypatch):
    """Source-citation statement stays; no external-expert-audit claim."""
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    assert ('Questions draw on California BBS statutes and regulations and '
            'the NASW Code of Ethics, organized around the exam outline.'
            ) in text
    assert 'Explanations include source citations.' in text
    assert 'report content that seems incorrect or unclear.' in text
    assert 'audited' not in text.lower()


def test_disclaimer_matches_dictated_copy(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    assert ('ClickCert is not official exam material and is not affiliated '
            'with the BBS, Pearson VUE, NASW, or ASWB.') in text
    assert 'It is not legal advice and does not guarantee a passing score.' \
        in text


def test_link_row_targets_and_labels(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    assert 'Privacy Policy' in text and 'href="/privacy"' in block
    assert 'Terms of Use' in text and 'href="/terms"' in block
    assert ('Contact' in text
            and 'href="mailto:support@clickcert.org"' in block)


def test_version_line_renders_in_production_context(tmp_path, monkeypatch):
    """The version line must render outside staging too (prod branch of the
    context processor), from APP_VERSION — no separate modal string."""
    html, block = _signed_in_about(tmp_path, monkeypatch)
    assert f'Version {app_mod.APP_VERSION}' in _visible_text(block)
    assert re.search(r'<p class="about-version"><small class="muted">Version ', block)
    assert block.index('class="about-version"') > block.index('class="about-links"')


def test_version_line_derives_from_app_version(tmp_path, monkeypatch):
    """Dynamic binding: the modal version comes from APP_VERSION, so bumping
    the constant re-renders the modal without a template edit."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    monkeypatch.setattr(app_mod, 'APP_VERSION', 'v9.9.9-test')
    html = client.get('/app').data.decode()
    assert 'Version v9.9.9-test' in _visible_text(_about_block(html))


# --------------------------------------------------------------- conciseness

def test_about_copy_is_concise(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    words = len(_visible_text(block).split())
    assert words <= 260, f"About modal grew to {words} visible words"


def test_retired_prose_is_gone_from_modal(tmp_path, monkeypatch):
    html, block = _signed_in_about(tmp_path, monkeypatch)
    text = _visible_text(block)
    for stale in RETIRED_ABOUT_STRINGS:
        assert stale not in text, f"retired About prose still present: {stale}"


def test_site_footer_sentence_unchanged(tmp_path, monkeypatch):
    """Footnote is OUT OF SCOPE for v1.5.3: its exact sentence must survive
    the modal rewrite (guards the page-wide isolation above, too)."""
    html, _ = _signed_in_about(tmp_path, monkeypatch)
    assert ('Local study aid for the California LCSW Law &amp; Ethics exam.'
            ' Not affiliated with the BBS, Pearson VUE, NASW, or ASWB.'
            ' Not legal advice.') in html


import pytest
from test_mock_browser import exam_browser


@pytest.mark.parametrize('width', [390, 1280])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_about_browser_layout_version_and_close_controls(exam_browser, width, theme):
    from playwright.sync_api import expect
    page, *_ = exam_browser
    page.set_viewport_size({'width': width, 'height': 900})
    page.evaluate('(theme) => document.documentElement.dataset.theme=theme', theme)
    def open_about():
        if width <= 480:
            page.locator('#sn-open').click()
        else:
            page.locator('#sidenav').hover()
        page.locator('#about-btn').click()
        expect(page.locator('#about-modal')).to_be_visible()
    open_about()
    expect(page.locator('#about-title')).to_have_text('About ClickCert')
    from app import APP_VERSION
    expect(page.locator('.about-version')).to_have_text(f'Version {APP_VERSION}')
    style = page.locator('.about-version small').evaluate('''el => {
        const own=getComputedStyle(el), parent=getComputedStyle(el.parentElement);
        const probe=document.createElement('span'); probe.style.color='var(--muted)';
        el.appendChild(probe); const muted=getComputedStyle(probe).color; probe.remove();
        return {color:own.color,muted,size:parseFloat(own.fontSize),parent:parseFloat(parent.fontSize)};
    }''')
    assert style['color'] == style['muted'] and style['size'] < style['parent']
    assert page.locator('.about-version').evaluate('el => el === el.parentElement.lastElementChild')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.locator('#about-modal .modal').evaluate('el => el.scrollWidth <= el.clientWidth')
    for label, href in [('Privacy Policy','/privacy'),('Terms of Use','/terms'),('Contact','mailto:support@clickcert.org')]:
        expect(page.locator('#about-modal').get_by_role('link',name=label)).to_have_attribute('href', href)
    expect(page.locator('#about-close')).to_be_focused()
    page.keyboard.press('Escape')
    expect(page.locator('#about-modal')).to_be_hidden()
    open_about(); page.locator('#about-close').click()
    expect(page.locator('#about-modal')).to_be_hidden()
    open_about(); page.locator('#about-modal').click(position={'x': 2, 'y': 2})
    expect(page.locator('#about-modal')).to_be_hidden()