"""Mock start page: learner briefing, safe start action, and unavailable states."""
import re
import db as db_mod
from test_app import _mk_app, _signup_paid as _signup, _csrf


def page_for(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    return client, bank


def test_start_page_prioritizes_commitment_and_learning_goals(tmp_path, monkeypatch):
    client, _ = page_for(tmp_path, monkeypatch)
    response = client.get('/mock')
    html = response.data.decode()
    assert response.status_code == 200
    assert 'class="mock-start"' in html
    assert 'Practice under exam conditions' in html
    assert '75 questions' in html and '90 minutes' in html
    for text in ('Practice your pacing', 'Make decisions without hints', 'Find your next study focus', 'No pause', 'Start Mock Exam'):
        assert text in html
    assert 'Distribution:' not in html and '1A: 12' not in html
    assert 'name="csrf_token"' in html
    with db_mod.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM attempts').fetchone()[0] == 0


def test_secondary_details_explain_topics_and_preserve_scoring_note(tmp_path, monkeypatch):
    client, _ = page_for(tmp_path, monkeypatch)
    html = client.get('/mock').data.decode()
    assert '<summary>What topics are included?</summary>' in html
    assert '<summary>How the practice score works</summary>' in html
    assert not re.search(r'<details[^>]*\bopen\b', html)
    assert 'Consent, Confidentiality, and Privilege' in html
    assert '12 questions' in html and '18 questions' in html
    assert 'No pass/fail threshold is shown — the real exam uses equated' in html
    assert 'scaling with no published raw cut score.' in html
    assert 'Reloading the exam page retains' in html
    assert 'Leaving the exam' in html and 'abandons' in html


def test_no_bank_has_clear_unavailable_state_without_start(tmp_path, monkeypatch):
    client, _ = page_for(tmp_path, monkeypatch)
    import app
    monkeypatch.setattr(app, 'bank_ready', lambda conn: (None, {}))
    html = client.get('/mock').data.decode()
    assert 'Mock exam unavailable' in html
    assert 'No question bank is available yet' in html
    assert 'Start Mock Exam' not in html


def test_short_bank_explains_unavailable_state_in_plain_language(tmp_path, monkeypatch):
    client, bank = page_for(tmp_path, monkeypatch)
    import app
    monkeypatch.setattr(app, 'bank_ready', lambda conn: (bank, {'1A': 1}))
    html = client.get('/mock').data.decode()
    assert 'Mock exam unavailable' in html
    assert 'enough questions across all exam topics' in html
    assert 'Start Mock Exam' not in html
    assert 'Consent, Confidentiality, and Privilege' in html


def test_start_form_still_starts_real_exam_with_existing_blueprint(tmp_path, monkeypatch):
    client, _ = page_for(tmp_path, monkeypatch)
    token = _csrf(client)
    response = client.post('/mock/start', data={'csrf_token': token})
    assert response.status_code == 302 and '/mock/' in response.location
    with db_mod.connect() as conn:
        row = conn.execute('SELECT id,status,deadline,started_at FROM attempts').fetchone()
        assert row['status'] == 'in_progress'
        assert round(row['deadline'] - row['started_at']) == 90 * 60
        assert conn.execute('SELECT COUNT(*) FROM attempt_items WHERE attempt_id=?', (row['id'],)).fetchone()[0] == 75
