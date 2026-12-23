"""Owner-specified contact details and clear exam terminology."""
from html.parser import HTMLParser
from pathlib import Path
import re

import pytest
from test_app import _mk_app


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('path', ['/privacy', '/terms'])
def test_legal_contact_is_clickcert_support(tmp_path, monkeypatch, path):
    client, _ = _mk_app(tmp_path, monkeypatch)
    body = client.get(path).get_data(as_text=True)
    assert 'href="mailto:support@clickcert.org">support@clickcert.org</a>' in body
    if path == '/terms':
        assert 'href="https://clickcert.org">https://clickcert.org</a>' in body
        assert 'clickcert.atallah.link' not in body


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []

    def handle_data(self, data):
        self.text.append(data)

    def handle_starttag(self, tag, attrs):
        self.text.extend(value for key, value in attrs if key in ('aria-label', 'alt', 'title', 'content') and value)


def test_templates_use_full_mock_exam_name():
    issues = []
    for path in sorted((ROOT / 'templates').glob('*.html')):
        body = re.sub(r'{%.*?%}|{{.*?}}|{#.*?#}', '', path.read_text(), flags=re.S)
        # Only exact owner-dictated analytics copy is exempt; all other wording stays guarded.
        if path.name == 'analytics.html':
            body = body.replace("You're ready — sit a final mock to confirm.", '')
            body = body.replace('You’re ready — sit a final mock to confirm.', '')
            body = body.replace('No completed mock yet — your practice picture is below. Your score breakdown unlocks after your first completed mock exam.', '')
        parser = VisibleText()
        parser.feed(body)
        for text in parser.text:
            if re.search(r'\bmock(?:s|\(s\))?\b(?!\s+exams?\b)', text, re.I):
                issues.append((path.name, text.strip()))
    assert not issues, issues


def test_readiness_uses_full_mock_exam_name(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    import dashboard_metrics as metrics
    import db
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    bh = conn.execute('SELECT bank_hash FROM question_bank LIMIT 1').fetchone()[0]
    result = metrics.dashboard(conn, 99999, bh)
    conn.close()
    for condition in result['readiness']['checks']:
        for key in ('label', 'evidence'):
            assert not re.search(r'\bmock(?:s|\(s\))?\b(?!\s+exams?\b)', condition[key], re.I)
