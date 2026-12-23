"""Private source links: untrusted citations, exact PDF-page metadata and mounts."""
from html import unescape
from html.parser import HTMLParser

from flask import Flask
import pytest

from templating import register


class _Link(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.attrs = {}
        self.feed(str(markup))

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            assert not self.attrs
            self.attrs = dict(attrs)


@pytest.fixture
def source_app():
    app = Flask(__name__)
    app.add_url_rule('/sources/<name>', endpoint='source_pdf', view_func=lambda name: '')
    register(app)
    return app


@pytest.mark.parametrize('prefix', ['', '/lcsw'])
def test_source_link_carries_explicit_pdf_page_and_escaped_citation(source_app, prefix):
    ref = 'bbs-laws-regulations.pdf printed page 99 (PDF p. 12) <img src=x onerror=alert(1)>'
    with source_app.test_request_context('/', environ_overrides={'SCRIPT_NAME': prefix}):
        markup = source_app.jinja_env.filters['source_link'](ref)
    attrs = _Link(markup).attrs
    assert attrs['href'] == prefix + '/sources/bbs-laws-regulations.pdf'
    assert attrs['download'] == 'bbs-laws-regulations.pdf'  # safe no-JS fallback
    assert attrs['data-pdf-page'] == '12'  # never printed page 99
    assert attrs['data-source-citation'] == ref
    assert attrs['aria-haspopup'] == 'dialog'
    assert '<img' not in str(markup)
    assert '&lt;img' in str(markup)
    assert unescape(str(markup)).endswith(' printed page 99 (PDF p. 12) <img src=x onerror=alert(1)>')


@pytest.mark.parametrize('citation,page', [
    ('printed page 77 (PDF p. 12)', '12'),
    ('printed p. 77 [pdf page: 12]', '12'),
    ('PDF pp. 12–13', '12'),
    ('PDF pages 12-13', '12'),
    ('printed page 12; section 1.02', ''),
    ('PDF p. 0', ''),
    ('PDF p. -2', ''),
    ('PDF p. 2.5', ''),
    ('PDF p. 2; PDF p. 4', ''),
])
def test_only_unambiguous_explicit_pdf_indexes_become_jump_targets(source_app, citation, page):
    with source_app.test_request_context('/'):
        markup = source_app.jinja_env.filters['source_link']('bbs-laws-regulations.pdf ' + citation)
    assert _Link(markup).attrs['data-pdf-page'] == page


@pytest.mark.parametrize('ref', ['<svg onload=alert(1)>', 'bbs-laws-regulations.pdf \"><svg onload=alert(1)>', 'plain & citation', ''])
def test_every_safe_filter_branch_escapes_untrusted_source_text(source_app, ref):
    with source_app.test_request_context('/'):
        rendered = source_app.jinja_env.from_string('{{ ref|source_link|safe }}').render(ref=ref)
    assert '<svg' not in rendered
    assert 'onload=alert(1)>' not in rendered


def test_original_pdf_route_remains_authenticated_whitelisted_and_private(tmp_path, monkeypatch):
    import app as app_mod
    from test_app import _mk_app, _signup
    client, _ = _mk_app(tmp_path, monkeypatch, bank='')
    monkeypatch.setattr(app_mod, 'SOURCE_DIR', str(tmp_path))
    filename = 'bbs-laws-regulations.pdf'
    contents = b'%PDF-1.7 synthetic private original bytes'
    (tmp_path / filename).write_bytes(contents)
    signed_out = client.get('/sources/' + filename)
    assert signed_out.status_code == 302 and '/login' in signed_out.headers['Location']
    _signup(client, email='qa.pdf.routes@example.com')
    response = client.get('/sources/' + filename)
    assert response.status_code == 200 and response.data == contents
    assert response.mimetype == 'application/pdf'
    assert response.headers['Content-Disposition'] == 'attachment; filename=' + filename
    assert 'private' in response.headers['Cache-Control']
    assert 'no-store' in response.headers['Cache-Control']
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    ranged = client.get('/sources/' + filename, headers={'Range': 'bytes=0-7'})
    assert ranged.status_code == 206 and ranged.data == contents[:8]
    assert client.get('/sources/not-allowed.pdf').status_code == 404
    assert client.get('/sources/nasw-code-of-ethics.pdf').status_code == 404
    assert client.get('/sources/..%2Fapp.py').status_code == 404
    assert client.get('/static/sources/' + filename).status_code == 404


def test_pinned_pdfjs_distribution_is_complete_and_unmodified():
    import hashlib
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'static/vendor/pdfjs/6.4.299'
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['version'] == '6.4.299'
    assert manifest['build'] == 'd0991a0d5'
    assert manifest['source'] == 'https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.4.299.tgz'
    assert 'Apache License' in (root / 'LICENSE').read_text()
    assert 'pdfjsVersion = 6.4.299' in (root / 'pdf.min.mjs').read_text()
    assert 'pdfjsVersion = 6.4.299' in (root / 'pdf.worker.min.mjs').read_text()
    assert any(name.startswith('cmaps/') for name in manifest['files'])
    assert any(name.startswith('standard_fonts/') for name in manifest['files'])
    assert any(name.startswith('wasm/') for name in manifest['files'])
    for name, expected in manifest['files'].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected, name
    assert {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p.name != 'manifest.json'} == set(manifest['files'])


def test_source_reader_does_not_change_public_demo_or_auth_gate(tmp_path, monkeypatch):
    from test_app import _mk_app, _signup
    client, _ = _mk_app(tmp_path, monkeypatch)
    for path in ['/', '/login', '/register']:
        html = client.get(path).data.decode()
        assert 'source-reader.js' not in html and 'id="source-reader"' not in html
    assert client.get('/sources/bbs-laws-regulations.pdf').status_code == 302
    _signup(client, email='qa.pdf.shell@example.com')
    html = client.get('/app').data.decode()
    assert html.count('id="source-reader"') == 1
    assert '/static/source-reader.css?v=3' in html
    assert '/static/source-reader.js?v=3' in html
