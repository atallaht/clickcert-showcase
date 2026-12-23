"""Practice tie randomization; synthetic banks and disposable databases only."""
import random
import re
import json
from pathlib import Path

import pytest

import app as app_mod
import db as db_mod
from test_app import _mk_app, _signup_paid as _signup


@pytest.mark.parametrize('filt', ['all', 'Law', 'Ethics', '2B'])
def test_equal_priority_questions_can_choose_either_end(tmp_path, monkeypatch, filt):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db_mod.connect()
    rows = conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (bh,)).fetchall()
    eligible = [r for r in rows if filt == 'all' or r['domain'] == filt or r['section'] == filt]
    assert len(eligible) > 1
    for end in (0, -1):
        monkeypatch.setattr(random, 'choice', lambda candidates: candidates[end])
        with app_mod.app.test_request_context('/practice/next'):
            q, actual_filter, count = app_mod.eligible_question(conn, 1, bh, filt)
        assert q['qid'] == eligible[end]['qid']
        assert actual_filter == filt
        assert count == len(eligible)
    conn.close()


def _event(conn, bh, row, timestamp, pid=1):
    conn.execute(
        'INSERT INTO practice_events(profile_id,bank_hash,qid,section,domain,topic,outcome,created_at) '
        'VALUES(?,?,?,?,?,?,?,?)',
        (pid, bh, row['qid'], row['section'], row['domain'], row['topic'], 'skipped', timestamp))


def test_all_seen_randomizes_only_oldest_latest_event(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    with db_mod.connect() as conn:
        rows = conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (bh,)).fetchall()
        for row in rows:
            _event(conn, bh, row, 10 if row in rows[:3] else 20)
        _event(conn, bh, rows[0], 30)  # MAX, not first event, controls eligibility.
        for end in (0, -1):
            monkeypatch.setattr(random, 'choice', lambda candidates: candidates[end])
            with app_mod.app.test_request_context('/practice/next'):
                q, _, _ = app_mod.eligible_question(conn, 1, bh, 'all')
            assert q['qid'] == rows[1:3][end]['qid']


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_previous_question_excluded_even_when_oldest(tmp_path, monkeypatch, method):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    monkeypatch.setattr(random, 'choice', lambda candidates: candidates[0])
    with db_mod.connect() as conn:
        rows = conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (bh,)).fetchall()
        for row in rows[1:]:
            _event(conn, bh, row, 20)
        kwargs = {'query_string': {'last': rows[0]['qid']}} if method == 'GET' else {'data': {'last': rows[0]['qid']}}
        with app_mod.app.test_request_context('/practice/next', method=method, **kwargs):
            q, _, count = app_mod.eligible_question(conn, 1, bh, 'all')
        assert q['qid'] == rows[1]['qid']
        assert count == len(rows)


def test_single_question_empty_pool_invalid_filter_and_bank_isolation(tmp_path, monkeypatch):
    fixture = Path(app_mod.__file__).parent / 'fixtures/fixture-bank.json'
    bank = json.loads(fixture.read_text())
    bank['items'] = bank['items'][:1]
    bank_path = tmp_path / 'single-synthetic.json'
    bank_path.write_text(json.dumps(bank))
    client, bh = _mk_app(tmp_path, monkeypatch, bank=str(bank_path))
    _signup(client)
    with db_mod.connect() as conn:
        with app_mod.app.test_request_context('/practice/next?last=FIX-001'):
            q, filt, count = app_mod.eligible_question(conn, 1, bh, 'invalid')
            assert (q['qid'], filt, count) == ('FIX-001', 'all', 1)
            assert app_mod.eligible_question(conn, 1, bh, 'Ethics') == (None, 'Ethics', 0)
            assert app_mod.eligible_question(conn, 1, 'other-bank', 'all') == (None, 'all', 0)


def test_other_profile_events_and_mock_views_do_not_change_practice_priority(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    monkeypatch.setattr(random, 'choice', lambda candidates: candidates[0])
    with db_mod.connect() as conn:
        other_pid = db_mod.get_or_create_profile(conn, 'practice-other@example.invalid')[0]
        row = conn.execute('SELECT * FROM question_bank WHERE bank_hash=? ORDER BY qid', (bh,)).fetchone()
        _event(conn, bh, row, 100, other_pid)
        conn.execute('INSERT INTO question_views(profile_id,qid) VALUES(?,?)', (1, row['qid']))
        with app_mod.app.test_request_context('/practice/next'):
            q, _, _ = app_mod.eligible_question(conn, 1, bh, 'all')
        assert q['qid'] == row['qid']


@pytest.mark.parametrize('filt', ['all', 'Law', 'Ethics', '2B'])
def test_answers_and_unanswered_skips_exhaust_pool_before_repeat(tmp_path, monkeypatch, filt):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    monkeypatch.setattr(random, 'choice', lambda candidates: candidates[-1])
    with db_mod.connect() as conn:
        rows = conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (bh,)).fetchall()
    eligible = {r['qid'] for r in rows if filt == 'all' or r['domain'] == filt or r['section'] == filt}
    sequence = []
    for index in range(len(eligible)):
        response = client.get('/practice/next', query_string={'filter': filt})
        assert response.status_code == 200
        form = dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"', response.data.decode()))
        qid = form['qid']
        assert qid in eligible and qid not in sequence
        sequence.append(qid)
        if index % 2:
            result = client.post('/practice/answer', data=dict(form, choice='A', ajax='1'))
            assert result.status_code == 200
        else:
            result = client.post('/practice/skip', data=form)
            assert result.status_code == 302
    assert set(sequence) == eligible
    with db_mod.connect() as conn:
        events = conn.execute('SELECT qid,outcome FROM practice_events ORDER BY created_at,id').fetchall()
    assert [r['qid'] for r in events] == sequence
    assert all(events[i]['outcome'] == 'skipped' for i in range(0, len(events), 2))
    again = client.get('/practice/next', query_string={'filter': filt})
    assert re.search(r'name="qid" value="([^"]+)"', again.data.decode()).group(1) == sequence[0]


def test_about_describes_random_practice_ties_truthfully(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/app').data.decode()
    # v1.5.3: the concise About modal carries the randomization statement;
    # pinned inside #about-modal (the mock page links to /practice phrasing).
    marker = html.index('id="about-modal"')
    block = html[html.rfind('<div', 0, marker):html.index('<div class="sn-shell')]
    assert 'equally eligible questions appear in random order' in block
