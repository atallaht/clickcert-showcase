"""Favicon has an opaque theme-independent backing and a fresh cache URL."""
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SVG = '{http://www.w3.org/2000/svg}'


def test_favicon_white_background_covers_viewbox():
    root = ET.parse(ROOT / 'static/favicon.svg').getroot()
    background = list(root)[0]
    assert background.tag == SVG + 'rect'
    # Owner-requested: solid white plate, square with rounded corners (app-icon style)
    assert background.attrib == {'x': '0', 'y': '0', 'width': '333', 'height': '336', 'rx': '48', 'fill': '#ffffff'}


def test_favicon_links_have_white_background_cache_revision():
    linked = [p for p in (ROOT / 'templates').glob('*.html') if 'favicon.svg' in p.read_text()]
    # v1.9.0 adds the verify_email_success/invalid page families
    assert len(linked) == 12
    for p in linked:
        assert "filename='favicon.svg') }}?v=3" in p.read_text(), p.name
