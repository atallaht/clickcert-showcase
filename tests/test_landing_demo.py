"""The showcase sample is fictional and independent of any imported questions."""
import html

from test_app import _mk_app


def test_landing_demo_is_explicitly_synthetic_without_a_bank(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    for path in ('/', '/landing'):
        response = client.get(path)
        assert response.status_code == 200
        body = html.unescape(response.get_data(as_text=True))
        assert 'id="landing-demo"' in body
        assert 'data-question-id="DEMO-001"' in body
        assert 'data-correct="B"' in body
        for text in ('Synthetic demo:', 'not exam content', 'Fictional interface example', 'Flag for review'):
            assert text in body
        assert body.count('name="demo-choice"') == 4
        assert 'id="demo-submit"' in body
        assert 'id="demo-reset"' in body
        assert 'No account needed' in body
        assert 'landing-demo.js' in body
        assert '<noscript>' in body
        assert 'Build a study routine around the areas you want to improve.' not in body
