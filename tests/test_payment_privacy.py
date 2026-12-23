"""Checkout references must not enter analytics, replay, referrers or caches."""
import pytest
from test_app import _mk_app, _signup


@pytest.mark.parametrize('path', ['/purchase', '/purchase/complete?session_id=cs_private'])
def test_payment_pages_are_private(tmp_path, monkeypatch, path):
    monkeypatch.setenv('LCSW_STAGE', '')
    monkeypatch.setenv('STRIPE_SECRET_KEY', '')
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='qa.privacy@example.com')
    response = client.get(path)
    assert response.status_code == 200
    assert b'analytics.clickcert.org' not in response.data
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    assert response.headers['Cache-Control'] == 'no-store'
    # The portfolio snapshot has no production tracking embeds on any route.
    dashboard = client.get('/app')
    assert b'analytics.clickcert.org/script.js' not in dashboard.data
    assert b'analytics.clickcert.org/recorder.js' not in dashboard.data
