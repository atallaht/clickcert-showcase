"""Attempt-scoped review flags; isolated synthetic-bank databases only."""
import re
import sqlite3
import time

import pytest

import db as db_mod
from test_app import _csrf, _mk_app, _signup_paid as _signup
from test_exam_integrity import _start_mock


def setup_exam(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    token = _csrf(client)
    attempt = _start_mock(client)
    with db_mod.connect() as conn:
        qids = [r['qid'] for r in conn.execute(
            'SELECT qid FROM attempt_items WHERE attempt_id=? ORDER BY position',
            (attempt['id'],))]
    return client, attempt['id'], qids, token


def flag(client, aid, qid, token, value='1'):
    return client.post(f'/mock/{aid}/flag', data={
        'csrf_token': token, 'qid': qid, 'flagged': value})


def test_flag_persists_refresh_independently_of_answer(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    response = flag(client, aid, qids[0], token)
    assert response.status_code == 200
    assert response.json == {'status': 'saved', 'flagged': True}
    for choice in ('A', 'D'):
        client.post(f'/mock/{aid}/answer', data={
            'csrf_token': token, 'qid': qids[0], 'choice': choice, 'position': 0})
        page = client.get(f'/mock/{aid}').data.decode()
        assert re.search(r'class="qblock"[^>]*data-qid="' + qids[0] + r'"[^>]*data-flagged="true"', page)
    assert flag(client, aid, qids[0], token, '0').json['flagged'] is False
    page = client.get(f'/mock/{aid}').data.decode()
    assert re.search(r'class="qblock"[^>]*data-qid="' + qids[0] + r'"[^>]*data-flagged="false"', page)


@pytest.mark.parametrize('finish', ['submit', 'auto', 'sweep', 'abandon'])
def test_flags_discarded_when_attempt_ends(tmp_path, monkeypatch, finish):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    assert flag(client, aid, qids[0], token).status_code == 200
    if finish in ('submit', 'auto'):
        client.post(f'/mock/{aid}/submit', data={
            'csrf_token': token, 'auto': '1' if finish == 'auto' else '0'})
    else:
        if finish == 'sweep':
            with db_mod.connect() as conn:
                conn.execute('UPDATE attempts SET deadline=? WHERE id=?', (time.time()-60, aid))
        client.get('/app')
    with db_mod.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM attempt_review_flags WHERE attempt_id=?', (aid,)).fetchone()[0] == 0
    assert flag(client, aid, qids[0], token).status_code == 409
    next_attempt = _start_mock(client)
    assert 'data-flagged="true"' not in client.get(f"/mock/{next_attempt['id']}").data.decode()


def test_flag_security_and_attempt_isolation(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    assert flag(client, aid, qids[0], '').status_code == 400
    assert flag(client, aid, 'NOT-IN-ATTEMPT', token).status_code == 400
    assert flag(client, aid, qids[0], token, 'yes').status_code == 400
    assert flag(client, aid, qids[0], token).status_code == 200
    other = client.application.test_client()
    _signup(other, email='other@example.com')
    other_token = _csrf(other)
    assert flag(other, aid, qids[0], other_token).status_code == 409
    other_aid = _start_mock(other)['id']
    assert 'data-flagged="true"' not in other.get(f'/mock/{other_aid}').data.decode()
    assert flag(client, other_aid, qids[0], token).status_code == 409
    with db_mod.connect() as conn:
        conn.execute('UPDATE attempts SET deadline=? WHERE id=?', (time.time()-2, aid))
    assert flag(client, aid, qids[0], token, '0').status_code == 409


def test_answers_cannot_inject_questions_into_attempt(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    response = client.post(f'/mock/{aid}/answer', data={
        'csrf_token': token, 'qid': 'NOT-IN-SNAPSHOT', 'choice': 'A', 'position': 0})
    assert response.status_code == 400
    with db_mod.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM attempt_items WHERE attempt_id=?', (aid,)).fetchone()[0] == 75
    assert flag(client, aid, 'NOT-IN-SNAPSHOT', token).status_code == 400


def test_mock_instructions_describe_single_question_and_refresh(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    html = client.get('/mock').data.decode()
    assert 'one question at a time' in html
    assert 'Reloading the exam page retains' in html
    assert 'No pass/fail threshold is shown' in html
    assert 'questions on one page' not in html


def test_mock_taking_assets_have_synchronized_update_cachebuster(tmp_path, monkeypatch):
    client, aid, *_ = setup_exam(tmp_path, monkeypatch)
    html = client.get(f'/mock/{aid}').data.decode()
    assert '/static/mock.css?v=1.6.2-1' in html
    assert '/static/mock.js?v=1.5.2' in html
    assert '/static/question-views.js?v=1.5.2' in html
    assert 'Flags clear when you submit.' in html
    import app as app_mod
    assert f'Version {app_mod.APP_VERSION}' in html


def test_additive_flag_schema_is_idempotent_and_preserves_attempt_snapshot(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    conn = db_mod.connect()
    try:
        original = conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0]
        items = [tuple(row) for row in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))]
        # Simulate the pre-v1.5 schema, then exercise the real additive upgrade.
        conn.execute('DROP TABLE attempt_review_flags')
        conn.commit()
        db_mod.init_db(conn)
        db_mod.init_db(conn)
        assert conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0] == original
        assert [tuple(row) for row in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))] == items
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('INSERT INTO attempt_review_flags VALUES (?,?)', (aid, 'NOT-IN-ATTEMPT'))
        conn.rollback()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        conn.close()
    assert flag(client, aid, qids[0], token).status_code == 200
