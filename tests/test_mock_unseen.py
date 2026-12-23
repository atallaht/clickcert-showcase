"""Unseen-first selection and actual display tracking; disposable DBs only."""
import json
import random
import re
from collections import Counter

import analytics
import db as db_mod
from test_app import _mk_app, _signup_paid as _signup, _csrf
from test_mock_review import setup_exam
from test_mock_browser import exam_browser  # isolated real Chromium fixture


def expanded_bank(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect()
    pid, _ = db_mod.get_or_create_profile(conn, 'selector@example.com')
    # Add synthetic candidates only in the disposable DB, never bank source files.
    for section in analytics.SECTIONS:
        row = dict(conn.execute('SELECT * FROM question_bank WHERE section=? LIMIT 1', (section,)).fetchone())
        columns = list(row)
        for i in range(20):
            row['qid'] = f'EXTRA-{section}-{i:02}'
            conn.execute(f"INSERT INTO question_bank ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", list(row.values()))
    conn.commit()
    return conn, bh, pid


def test_random_unseen_first_preserves_exact_blueprint(tmp_path, monkeypatch):
    conn, bh, pid = expanded_bank(tmp_path, monkeypatch)
    seen = set()
    for row in conn.execute("SELECT * FROM question_bank WHERE qid LIKE 'FIX-%'").fetchall():
        seen.add(row['qid'])
        conn.execute('INSERT INTO practice_events(profile_id,bank_hash,qid,section,domain,topic,outcome,created_at) VALUES(?,?,?,?,?,?,?,0)',
                     (pid, bh, row['qid'], row['section'], row['domain'], row['topic'], 'skipped'))
    conn.commit()
    first, shortfall = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(1))
    second, _ = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(2))
    assert shortfall == []
    assert len(first) == len(set(first)) == 75
    assert not set(first) & seen
    sections = {r['qid']: r['section'] for r in conn.execute('SELECT qid,section FROM question_bank')}
    assert Counter(sections[q] for q in first) == Counter(analytics.MOCK_QUOTAS)
    assert first != second and set(first) != set(second)
    assert [sections[q] for q in first] != sorted(sections[q] for q in first)
    conn.close()


def test_answered_legacy_mock_seen_but_unanswered_allocation_not_seen(tmp_path, monkeypatch):
    conn, bh, pid = expanded_bank(tmp_path, monkeypatch)
    qids = [r['qid'] for r in conn.execute("SELECT qid FROM question_bank WHERE section='1A' ORDER BY qid")]
    aid = conn.execute("INSERT INTO attempts(profile_id,status,started_at,deadline,bank_hash,snapshot_json) VALUES(?,'abandoned',0,1,?,'[]')", (pid, bh)).lastrowid
    for i, qid in enumerate(qids):
        conn.execute('INSERT INTO attempt_items(attempt_id,qid,position,selected) VALUES(?,?,?,?)',
                     (aid, qid, i, 'A' if i < len(qids)-2 else None))
    conn.commit()
    chosen, shortfall = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(3))
    assert not shortfall
    # The two unanswered legacy allocations remain unseen and MUST be included.
    assert set(qids[-2:]) <= set(chosen)
    assert len(set(chosen) & set(qids[:-2])) == analytics.MOCK_QUOTAS['1A'] - 2
    other, _ = db_mod.get_or_create_profile(conn, 'other-selector@example.com')
    own, _ = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(4))
    fresh, _ = analytics.select_mock_questions(conn, bh, other, rng=random.Random(4))
    assert own != fresh
    # All-seen still provides a full unique attempt.
    conn.execute("UPDATE attempt_items SET selected='B' WHERE attempt_id=?", (aid,))
    chosen, _ = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(5))
    assert len(chosen) == len(set(chosen)) == 75
    columns = [r['name'] for r in conn.execute('PRAGMA table_info(question_bank)')]
    for row in conn.execute("SELECT * FROM question_bank WHERE section!='1C'").fetchall():
        values = dict(row, bank_hash='short-bank')
        conn.execute(f"INSERT INTO question_bank ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", [values[c] for c in columns])
    chosen, shortfall = analytics.select_mock_questions(conn, 'short-bank', pid, rng=random.Random(6))
    assert shortfall == [('1C', 0, 9)]
    assert len(chosen) == 66  # no borrowing from another section
    conn.close()


def test_practice_display_ack_is_signed_csrf_protected_and_used_by_selector(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/practice/next').data.decode()
    qid = re.search(r'name="qid" value="([^"]+)"', html).group(1)
    ref = re.search(r'name="served_ref" value="([^"]+)"', html).group(1)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    payload = dict(qid=qid, served_ref=ref, csrf_token=token)
    assert client.post('/practice/view', data=payload).status_code == 200
    assert client.post('/practice/view', data=payload).status_code == 200
    assert client.post('/practice/view', data=dict(payload, csrf_token='')).status_code == 400
    assert client.post('/practice/view', data=dict(payload, qid='forged')).status_code == 400
    assert client.post('/practice/view', data=dict(payload, served_ref='forged')).status_code == 400
    anonymous = client.application.test_client()
    assert anonymous.post('/practice/view', data=payload).status_code == 302
    other = client.application.test_client()
    _signup(other, email='other@example.com')
    assert other.post('/practice/view', data=dict(payload, csrf_token=_csrf(other))).status_code == 400
    with db_mod.connect() as conn:
        pid = conn.execute("SELECT id FROM profiles WHERE email='a@example.com'").fetchone()[0]
        assert [tuple(r) for r in conn.execute('SELECT profile_id,qid FROM question_views')] == [(pid, qid)]
        assert conn.execute('SELECT COUNT(*) FROM practice_events').fetchone()[0] == 0
        # Same-QID views carry across bank releases, but never across users.
        row = dict(conn.execute('SELECT * FROM question_bank WHERE qid=?', (qid,)).fetchone())
        columns = list(row)
        row['qid'] = 'NEW-UNSEEN'
        conn.execute(f"INSERT INTO question_bank ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", list(row.values()))
        chosen, _ = analytics.select_mock_questions(conn, bh, pid)
        assert qid not in chosen and 'NEW-UNSEEN' in chosen
        assert 'data-view-url="/practice/view"' in html


def test_mock_view_tracks_only_acknowledged_items_and_preserves_history(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    with db_mod.connect() as conn:
        original = conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0]
        order = [tuple(r) for r in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))]
    html = client.get(f'/mock/{aid}').data.decode()
    payload = dict(qid=qids[2], csrf_token=token)
    assert client.post(f'/mock/{aid}/view', data=payload).status_code == 200
    assert client.post(f'/mock/{aid}/view', data=payload).status_code == 200
    assert client.post(f'/mock/{aid}/view', data=dict(payload, csrf_token='')).status_code == 400
    assert client.post(f'/mock/{aid}/view', data=dict(payload, qid='NOT-ALLOCATED')).status_code == 400
    assert client.application.test_client().post(f'/mock/{aid}/view', data=payload).status_code == 302
    other = client.application.test_client()
    _signup(other, email='other@example.com')
    assert other.post(f'/mock/{aid}/view', data=dict(payload, csrf_token=_csrf(other))).status_code == 409
    with db_mod.connect() as conn:
        assert [r['qid'] for r in conn.execute('SELECT qid FROM question_views')] == [qids[2]]
        db_mod.init_db(conn)
        db_mod.init_db(conn)
        assert conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0] == original
        assert [tuple(r) for r in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))] == order
    client.get('/app')  # abandonment must retain actual exposure, not allocated items
    assert client.post(f'/mock/{aid}/view', data=payload).status_code == 409
    with db_mod.connect() as conn:
        assert [r['qid'] for r in conn.execute('SELECT qid FROM question_views')] == [qids[2]]
        assert conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0] == original
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert f'data-view-url="/mock/{aid}/view"' in html


def test_start_passes_profile_and_freezes_snapshot_order(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    called = []
    real = analytics.select_mock_questions
    def selector(conn, bank_hash, profile_id=None):
        called.append(profile_id)
        return real(conn, bank_hash, profile_id)
    monkeypatch.setattr(analytics, 'select_mock_questions', selector)
    response = client.post('/mock/start', data={'csrf_token': _csrf(client)})
    with db_mod.connect() as conn:
        pid = conn.execute("SELECT id FROM profiles WHERE email='a@example.com'").fetchone()[0]
        assert called == [pid]
        attempt = conn.execute('SELECT * FROM attempts').fetchone()
        snapshot = attempt['snapshot_json']
        qids = [r['qid'] for r in conn.execute('SELECT qid FROM attempt_items ORDER BY position')]
        assert [q['id'] for q in json.loads(snapshot)['questions']] == qids
        assert attempt['deadline'] - attempt['started_at'] == 90 * 60
        assert conn.execute('SELECT COUNT(*) FROM question_views').fetchone()[0] == 0
    client.get(response.location)
    client.post(f"/mock/{attempt['id']}/submit", data={'csrf_token': _csrf(client), 'auto': '1'})
    before = client.get(f"/results/{attempt['id']}").data
    client.post('/mock/start', data={'csrf_token': _csrf(client)})
    with db_mod.connect() as conn:
        assert conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (attempt['id'],)).fetchone()[0] == snapshot
        assert [r['qid'] for r in conn.execute('SELECT qid FROM attempt_items WHERE attempt_id=? ORDER BY position', (attempt['id'],))] == qids
    assert client.get(f"/results/{attempt['id']}").data == before


def test_browser_records_displayed_not_hidden_mock_items(exam_browser):
    import time
    page, client, aid, qids, token, base = exam_browser
    def viewed():
        with db_mod.connect() as conn:
            return {r['qid'] for r in conn.execute('SELECT qid FROM question_views')}
    deadline = time.monotonic() + 5
    while not viewed() and time.monotonic() < deadline:
        time.sleep(.05)
    assert viewed() == {qids[0]}
    # Visibility events may acknowledge the previous question concurrently.
    # Wait for the specific displayed QID, not any /view response.
    from urllib.parse import parse_qs
    def acknowledgement(qid):
        return lambda response: (response.url.endswith(f'/mock/{aid}/view') and
            parse_qs(response.request.post_data or '').get('qid') == [qid])
    with page.expect_response(acknowledgement(qids[1])) as response:
        page.locator('#next-question').click()
    assert response.value.status == 200
    response.value.finished()
    with page.expect_response(acknowledgement(qids[74])) as response:
        page.locator('#qnav-75').click()
    assert response.value.status == 200
    response.value.finished()
    assert viewed() == {qids[0], qids[1], qids[74]}
    page.reload()
    page.wait_for_load_state('networkidle')
    assert viewed() == {qids[0], qids[1], qids[74]}


def test_browser_records_unanswered_practice_display(exam_browser):
    page, client, aid, qids, token, base = exam_browser
    with page.expect_response('**/practice/view') as response:
        page.goto(base + '/practice/next')
    assert response.value.status == 200
    qid = page.locator('.qcard').get_attribute('data-qid')
    with db_mod.connect() as conn:
        assert conn.execute('SELECT 1 FROM question_views WHERE qid=?', (qid,)).fetchone()
        assert conn.execute('SELECT COUNT(*) FROM practice_events').fetchone()[0] == 0


def test_delete_all_history_clears_only_own_views(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    assert client.post(f'/mock/{aid}/view', data={'csrf_token': token, 'qid': qids[0]}).status_code == 200
    with db_mod.connect() as conn:
        other, _ = db_mod.get_or_create_profile(conn, 'other-history@example.com')
        conn.execute('INSERT INTO question_views VALUES(?,?)', (other, qids[0]))
    response = client.post('/options', data={'csrf_token': token, 'action': 'delete_history', 'confirm_email': 'a@example.com'})
    assert response.status_code == 200
    with db_mod.connect() as conn:
        assert [tuple(r) for r in conn.execute('SELECT * FROM question_views')] == [(other, qids[0])]


def test_version_and_unseen_instructions(tmp_path, monkeypatch):
    import app as app_mod
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/mock').data.decode()
    assert f'Version {app_mod.APP_VERSION}' in html
    assert 'Unseen questions first' in html
    assert 'randomly' in html and 'practice or a mock' in html
    assert 'Older unanswered views' in html
    # v1.5.3: 'unseen-first' must still describe the app somewhere on /app —
    # the concise About modal carries the dictated phrasing.
    marker = client.get('/app').data.decode().index('id="about-modal"')
    about = client.get('/app').data.decode()
    about = about[about.rfind('<div', 0, marker):about.index('<div class="sn-shell')]
    assert 'Unseen-first selection' in about
    assert 'Recorded question views are retained' in client.get('/options').data.decode()


def test_additive_view_migration_leaves_legacy_attempts_untouched(tmp_path, monkeypatch):
    client, aid, qids, token = setup_exam(tmp_path, monkeypatch)
    with db_mod.connect() as conn:
        snapshot = conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0]
        items = [tuple(r) for r in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))]
        conn.execute('DROP TABLE question_views')
        conn.commit()
        db_mod.init_db(conn)
        db_mod.init_db(conn)
        assert conn.execute('SELECT COUNT(*) FROM question_views').fetchone()[0] == 0
        assert conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()[0] == snapshot
        assert [tuple(r) for r in conn.execute('SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position', (aid,))] == items
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


def test_all_seen_uses_random_unique_section_fill_and_user_isolation(tmp_path, monkeypatch):
    conn, bh, pid = expanded_bank(tmp_path, monkeypatch)
    qids = [r['qid'] for r in conn.execute('SELECT qid FROM question_bank WHERE bank_hash=?', (bh,))]
    conn.executemany('INSERT INTO question_views VALUES(?,?)', [(pid, qid) for qid in qids])
    # Leave two unseen candidates per section; both must be selected for this user.
    unseen = set()
    for section in analytics.SECTIONS:
        ids = [r['qid'] for r in conn.execute('SELECT qid FROM question_bank WHERE bank_hash=? AND section=? ORDER BY qid LIMIT 2', (bh,section))]
        unseen.update(ids)
        conn.executemany('DELETE FROM question_views WHERE profile_id=? AND qid=?', [(pid, qid) for qid in ids])
    own, _ = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(10))
    assert unseen <= set(own)
    other, _ = db_mod.get_or_create_profile(conn, 'fresh-view@example.com')
    fresh, _ = analytics.select_mock_questions(conn, bh, other, rng=random.Random(10))
    assert own != fresh
    conn.executemany('INSERT INTO question_views VALUES(?,?)', [(pid, qid) for qid in unseen])
    first, shortfall = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(11))
    second, _ = analytics.select_mock_questions(conn, bh, pid, rng=random.Random(12))
    sections = {r['qid']:r['section'] for r in conn.execute('SELECT qid,section FROM question_bank WHERE bank_hash=?', (bh,))}
    assert not shortfall and len(first) == len(set(first)) == 75
    assert Counter(sections[q] for q in first) == Counter(analytics.MOCK_QUOTAS)
    assert first != second and set(first) != set(second)
    conn.close()


def test_failed_view_ack_is_visible_and_retry_recovers(exam_browser):
    from playwright.sync_api import expect
    page, client, aid, qids, token, base = exam_browser
    page.route(f'**/mock/{aid}/view', lambda route: route.fulfill(status=503, body='unavailable'))
    page.locator('#next-question').click()
    expect(page.locator('#view-status')).to_contain_text('Question view not recorded')
    with db_mod.connect() as conn:
        assert not conn.execute('SELECT 1 FROM question_views WHERE qid=?', (qids[1],)).fetchone()
    page.unroute(f'**/mock/{aid}/view')
    page.get_by_role('button', name='Retry view tracking').click()
    expect(page.locator('#view-status')).to_be_hidden()
    with db_mod.connect() as conn:
        assert conn.execute('SELECT 1 FROM question_views WHERE qid=?', (qids[1],)).fetchone()
