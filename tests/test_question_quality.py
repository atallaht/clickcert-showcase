"""Synthetic-bank vertical tests for immutable serving and quality review."""
import json
import re
import sqlite3
from pathlib import Path

import pytest
import db
import importer
from test_app import _mk_app, _signup_paid as _signup, _csrf


import secrets


def admin_client(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email='quality-admin@example.com', password=secrets.token_urlsafe(24) + 'A1')
    with db.connect() as conn:
        conn.execute("UPDATE profiles SET role='admin' WHERE email='quality-admin@example.com'")
    return c, bh


def test_admin_activation_requires_confirmation_and_expected_active(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    with db.connect() as conn:
        other = candidate(tmp_path, conn)
    page = c.get('/admin/banks')
    assert page.status_code == 200 and other.encode() in page.data
    assert 'Confirm full-bank activation' in page.data.decode()
    assert 'expected_active' in page.data.decode()
    assert '<h2>Bank releases</h2>' not in c.get('/admin/question-feedback').data.decode()
    payload = dict(csrf_token=_csrf(c), bank_hash=other, expected_active=active)
    assert c.post('/admin/banks/activate', data=payload).status_code == 400
    assert c.post('/admin/banks/activate', data=dict(payload, confirm='yes')).status_code == 302
    with db.connect() as conn:
        assert importer.current_bank(conn) == other
    assert c.post('/admin/banks/activate', data=dict(payload, confirm='yes')).status_code == 409
    assert c.post('/admin/banks/activate', data=dict(payload, confirm='yes', expected_active=other, bank_hash=active)).status_code == 302


def served_form(c):
    # Revision fixtures mutate FIX-001 explicitly; keep their serving choice
    # deterministic without changing production's random practice tie-break.
    from unittest.mock import patch
    with patch('app.random.choice', side_effect=lambda rows: min(rows, key=lambda r: r['qid'])):
        html = c.get('/practice/next').data.decode()
    fields = dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"', html))
    return fields, html


def test_unlike_deletes_exact_profile_revision_and_survives_reload(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer', data=dict(form, choice='A', ajax='1'))
    c.post('/practice/feedback', data=dict(form, vote='up', ajax='1'))
    result = c.post('/practice/answer', data=dict(form, choice='A')).data.decode()
    assert 'value="remove" id="quality-up"' in result
    with db.connect() as conn:
        row = conn.execute('SELECT * FROM question_feedback').fetchone()
        other_pid = db.get_or_create_profile(conn, 'unlike-other@example.invalid')[0]
        conn.execute('INSERT INTO question_feedback VALUES(?,?,?,?,?,?,?,?)',
                     ('other-like', other_pid, row['revision_id'], 'up', None, '', 1, 1))
        conn.commit()
    assert c.post('/practice/feedback', data=dict(form, vote='remove', csrf_token='')).status_code == 400
    assert c.post('/practice/feedback', data=dict(form, vote='remove', served_ref='tampered')).status_code == 400
    assert c.post('/practice/feedback', data=dict(form, vote='remove', qid='FIX-002')).status_code == 400
    import app as app_mod
    with app_mod.app.test_request_context():
        wrong_profile_ref = app_mod.sign_served(active, form['qid'], other_pid)
    assert c.post('/practice/feedback', data=dict(form, vote='remove', served_ref=wrong_profile_ref)).status_code == 400
    removed = c.post('/practice/feedback', data=dict(form, vote='remove', ajax='1'))
    assert removed.status_code == 200 and removed.json['vote'] == ''
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM question_feedback WHERE profile_id=?', (row['profile_id'],)).fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM question_feedback WHERE profile_id=?', (other_pid,)).fetchone()[0] == 1
    restored = c.post('/practice/feedback', data=dict(form, vote='open')).data.decode()
    assert 'data-saved-vote=""' in restored and 'Feedback removed.' in c.post('/practice/feedback', data=dict(form, vote='remove')).data.decode()


def test_unlike_old_signed_revision_never_deletes_new_revision_or_report(tmp_path, monkeypatch):
    import question_quality as quality
    c, active = admin_client(tmp_path, monkeypatch)
    old, _ = served_form(c)
    c.post('/practice/answer', data=dict(old, choice='A', ajax='1'))
    c.post('/practice/feedback', data=dict(old, vote='up', ajax='1'))
    with db.connect() as conn:
        other = candidate(tmp_path, conn, mutate=lambda items: items[0].update(rationale='Synthetic new revision'))
        quality.activate(conn, other, active)
    current, _ = served_form(c)
    import app as app_mod
    with db.connect() as conn:
        pid = conn.execute('SELECT profile_id FROM question_feedback').fetchone()[0]
    with app_mod.app.test_request_context():
        current['served_ref'] = app_mod.sign_served(other, old['qid'], pid)
    current['qid'] = old['qid']
    c.post('/practice/answer', data=dict(current, choice='A', ajax='1'))
    c.post('/practice/feedback', data=dict(current, vote='down', reason='confusing', comment='Preserve report', ajax='1'))
    assert c.post('/practice/feedback', data=dict(old, vote='remove', ajax='1')).json['vote'] == ''
    with db.connect() as conn:
        rows = conn.execute('SELECT * FROM question_feedback').fetchall()
        assert len(rows) == 1 and rows[0]['comment'] == 'Preserve report'
        assert rows[0]['revision_id'] == conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?', (other,current['qid'])).fetchone()[0]
    stale_remove = c.post('/practice/feedback', data=dict(current, vote='remove', ajax='1'))
    assert stale_remove.json['vote'] == 'down' and stale_remove.json['comment'] == 'Preserve report'
    unchanged = c.post('/practice/feedback', data=dict(current, vote='remove')).data.decode()
    assert 'Feedback unchanged.' in unchanged and 'data-saved-vote="down"' in unchanged


def test_served_answer_uses_exact_revision_after_bank_activation(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, html = served_form(c)
    assert 'served_ref' in form
    with db.connect() as conn:
        original = conn.execute('SELECT correct FROM question_bank WHERE bank_hash=? AND qid=?', (active, form['qid'])).fetchone()[0]
        changed = 'B' if original != 'B' else 'C'
        other = candidate(tmp_path, conn, mutate=lambda items: items[0].update(correct=changed))
        import question_quality as quality
        quality.activate(conn, other, active)
    response = c.post('/practice/answer', data=dict(form, choice=original, ajax='1'), headers={'Accept':'text/html'})
    assert response.status_code == 200
    assert json.loads(response.data.decode().strip().split('\n')[0])['correct'] is True
    with db.connect() as conn:
        event = conn.execute('SELECT * FROM practice_events ORDER BY id DESC LIMIT 1').fetchone()
        assert event['bank_hash'] == active and event['revision_id']
    assert c.post('/practice/answer', data=dict(form, served_ref='tampered', choice='A')).status_code == 400
    assert c.post('/practice/skip', data=dict(form, qid='FIX-002')).status_code == 400


def test_feedback_upserts_only_after_answer_with_strict_negative_reason(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, html = served_form(c)
    assert c.post('/practice/feedback', data=dict(form, vote='up')).status_code == 409
    assert c.post('/practice/answer', data=dict(form, choice='A', ajax='1')).status_code == 200
    up = c.post('/practice/feedback', data=dict(form, vote='up', ajax='1'))
    assert up.status_code == 200 and up.json['vote'] == 'up'
    for invalid in ('', 'wrong', 'factual,confusing'):
        assert c.post('/practice/feedback', data=dict(form, vote='down', reason=invalid)).status_code == 400
    assert c.post('/practice/feedback', data=dict(form, vote='down', reason='confusing', comment='x' * 2001)).status_code == 400
    down = c.post('/practice/feedback', data=dict(form, vote='down', reason='confusing', comment='<script>data</script>', ajax='1'))
    assert down.status_code == 200
    with db.connect() as conn:
        rows = conn.execute('SELECT * FROM question_feedback').fetchall()
        assert len(rows) == 1 and rows[0]['reason'] == 'confusing'
        assert rows[0]['revision_id'] == conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?',(active,form['qid'])).fetchone()[0]
    # A normal browser/no-JS answer is a complete usable page, not a fragment.
    result = c.post('/practice/answer', data=dict(form, choice='A')).data.decode()
    assert '<!doctype html>' in result.lower() and '>Next<' in result
    assert 'aria-label="Helpful"' in result and 'aria-label="Unhelpful"' in result
    assert 'Was this question helpful?' not in result
    assert 'data-saved-vote="down"' in result
    assert c.post('/practice/feedback', data=dict(form, vote='up')).status_code == 200


def test_admin_table_aggregates_current_membership_not_old_revision(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer', data=dict(form, choice='A', ajax='1'))
    c.post('/practice/feedback', data=dict(form, vote='down', reason='factual', comment='Synthetic allegation', ajax='1'))
    html = c.get('/admin/question-feedback?search=FIX-001').data.decode()
    assert 'data-qid="FIX-001"' in html and 'data-qid="FIX-002"' not in html
    assert '1 voter' in html and 'Insufficient data' in html and 'Factually incorrect' in html
    with db.connect() as conn:
        other = candidate(tmp_path, conn, mutate=lambda items: items[0].update(rationale='Replacement explanation'))
        import question_quality as quality
        quality.activate(conn, other, active)
    html = c.get('/admin/question-feedback?search=FIX-001').data.decode()
    assert 'v2' in html and '0 voters' in html
    assert c.get('/admin/question-feedback?reason=factual').data.decode().count('data-qid=') == 0
    assert c.get('/admin/question-feedback?per_page=10').data.decode().count('data-qid=') == 10
    assert 'Question feedback' in c.get('/admin').data.decode()


def test_negative_percentage_uses_voters_and_is_rendered_explicitly(tmp_path,monkeypatch):
    import question_quality as quality
    c,active=admin_client(tmp_path,monkeypatch)
    with db.connect() as conn:
        rid=conn.execute("SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid='FIX-001'",(active,)).fetchone()[0]
        for i in range(5):
            pid=db.get_or_create_profile(conn,f'rate-{i}@example.invalid')[0]
            conn.execute('INSERT INTO question_feedback VALUES(?,?,?,?,?,?,?,?)',(f'rate-{i}',pid,rid,'up' if i<2 else 'down',None if i<2 else 'factual','',100,100))
        conn.commit()
        row=next(r for r in quality.current_rows(conn,active) if r['qid']=='FIX-001')
        detail=quality.revision_detail(conn,'FIX-001')
        assert row['negative_rate']==60 and detail['ratings']['negative_rate']==60
    for path in ('/admin/question-feedback?search=FIX-001','/admin/question-feedback/FIX-001'):
        html=c.get(path).data.decode()
        assert '60.0% negative (3/5)' in html
        assert '40.0%' not in html
    assert 'Voters / negative rate' in c.get('/admin/question-feedback').data.decode()


def test_admin_factual_priority_and_negative_rate_sort_put_small_samples_last(tmp_path,monkeypatch):
    import question_quality as quality
    c,active=admin_client(tmp_path,monkeypatch)
    with db.connect() as conn:
        for qid,n,downs,factuals in [('FIX-002',5,3,3),('FIX-003',5,4,1),('FIX-001',1,1,1)]:
            rid=conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?',(active,qid)).fetchone()[0]
            for i in range(n):
                pid=db.get_or_create_profile(conn,f'sort-{qid}-{i}@example.invalid')[0]
                conn.execute('INSERT INTO question_feedback VALUES(?,?,?,?,?,?,?,?)',(f'sort-{qid}-{i}',pid,rid,'down' if i<downs else 'up','factual' if i<factuals else 'confusing' if i<downs else None,'',100,100))
        conn.commit()
        assert quality.table_page(conn,active,{})['rows'][0]['qid']=='FIX-002'
        assert quality.table_page(conn,active,dict(sort='factual',direction='desc'))['rows'][0]['qid']=='FIX-002'
        for direction,expected in [('desc',['FIX-003','FIX-002']),('asc',['FIX-002','FIX-003'])]:
            rows=quality.table_page(conn,active,dict(sort='negative_rate',direction=direction))['rows']
            assert [r['qid'] for r in rows[:2]]==expected
            assert all(r['negative_rate'] is None for r in rows[2:])
    html=c.get('/admin/question-feedback').data.decode()
    assert '<option value="factual" selected>Factually incorrect reports</option>' in html
    assert '<option value="negative_rate"' in html and '>Negative rate</option>' in html
    assert '<option value="needs_revision"' in html and '>Needs revision</option>' in html


def test_new_feedback_timestamps_are_utc_without_changing_history_timezone(tmp_path,monkeypatch):
    import datetime
    import time
    import app as app_mod
    import question_quality as quality
    import feedback_packets
    c,active=admin_client(tmp_path,monkeypatch)
    stamp=datetime.datetime(2026,1,2,3,4,tzinfo=datetime.timezone.utc).timestamp()
    with db.connect() as conn:
        rid=conn.execute("SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid='FIX-001'",(active,)).fetchone()[0]
        pid=db.get_or_create_profile(conn,'utc-fixture@example.invalid')[0]
        conn.execute('INSERT INTO question_feedback VALUES(?,?,?,?,?,?,?,?)',('utc-report',pid,rid,'down','factual','',stamp,stamp))
        conn.commit()
        with monkeypatch.context() as clock:
            clock.setattr(time,'time',lambda:stamp)
            quality.save_review(conn,'FIX-001',rid,dict(status='investigating',evidence='Evidence',requested_fixes='Check',acceptance_criteria='PASS'))
            fingerprint=conn.execute('SELECT fingerprint FROM question_revisions WHERE id=?',(rid,)).fetchone()[0]
            packet_id=feedback_packets.export_packet(conn,'FIX-001',rid,fingerprint,dict(status='investigating',requested_fixes='Check',acceptance_criteria='PASS'))
    try:
        with monkeypatch.context() as timezone:
            timezone.setenv('TZ','Etc/GMT+8')
            time.tzset()
            assert app_mod.app.jinja_env.filters['datetime_fmt'](stamp)=='2026-01-01 19:04'
            detail=c.get('/admin/question-feedback/FIX-001').data.decode()
            export_link=re.search(r'href="([^"]+)"[^>]*>Packet <code>'+packet_id,detail)
            assert export_link is not None
            for path in ('/admin/question-feedback?search=FIX-001','/admin/question-feedback/FIX-001',export_link.group(1)):
                html=c.get(path).data.decode()
                assert '2026-01-02 03:04' in html
                assert '2026-01-01 19:04' not in html
            assert detail.count('2026-01-02 03:04 UTC')==4  # report, saved review x2, export
            assert app_mod.app.jinja_env.filters['datetime_utc_fmt'](stamp)=='2026-01-02 03:04'
    finally:
        time.tzset()


def test_detail_selects_exact_snapshot_and_saves_revision_review(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer', data=dict(form,choice='A',ajax='1'))
    c.post('/practice/feedback',data=dict(form,vote='down',reason='unrelated',comment='<script>untrusted</script>',ajax='1'))
    with db.connect() as conn:
        rid = conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?',(active,form['qid'])).fetchone()[0]
        old_stem = conn.execute('SELECT stem FROM question_bank WHERE bank_hash=? AND qid=?',(active,form['qid'])).fetchone()[0]
        other = candidate(tmp_path,conn,mutate=lambda items:items[0].update(stem='Changed synthetic stem'))
        import question_quality as quality
        quality.activate(conn,other,active)
    path = '/admin/question-feedback/' + form['qid']
    current = c.get(path).data.decode()
    assert 'Changed synthetic stem' in current and 'Current · v2' in current
    archived = c.get(path + '?revision=' + str(rid)).data.decode()
    assert old_stem in archived and 'Archived · v1' in archived
    assert '&lt;script&gt;untrusted&lt;/script&gt;' in archived
    assert 'quality-admin@example.com' not in archived.split('<h1>')[1]  # no report identity
    payload = dict(csrf_token=_csrf(c),revision_id=rid,status='needs_revision',evidence='Verified synthetic source evidence',requested_fixes='Clarify scope',acceptance_criteria='One best answer')
    assert c.post(path+'/review',data=payload).status_code == 302
    refreshed = c.get(path+'?revision='+str(rid)).data.decode()
    assert 'Clarify scope' in refreshed and 'One best answer' in refreshed
    with db.connect() as conn:
        assert conn.execute('SELECT status FROM revision_reviews WHERE revision_id=?',(rid,)).fetchone()[0]=='needs_revision'
        assert conn.execute('SELECT COUNT(*) FROM review_history WHERE revision_id=?',(rid,)).fetchone()[0]==1
    assert c.post(path+'/review',data=dict(payload,status='fixed')).status_code==400


def test_compare_reports_real_counts_windows_and_content_changes(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer',data=dict(form,choice='A',ajax='1'))
    c.post('/practice/feedback',data=dict(form,vote='down',reason='confusing',ajax='1'))
    with db.connect() as conn:
        old = conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?',(active,form['qid'])).fetchone()[0]
        other = candidate(tmp_path,conn,mutate=lambda items:items[0].update(rationale='Changed comparison rationale'))
        import question_quality as quality
        quality.activate(conn,other,active)
    page = c.get('/admin/question-feedback/'+form['qid']+'?compare='+str(old)).data.decode()
    assert 'Compare versions' in page and 'Changed comparison rationale' in page
    assert 'Equal elapsed window' in page and 'UTC' in page
    assert '1 unhelpful' in page and '0 unhelpful' in page
    assert 'voluntary response bias' in page and 'not causal proof' in page
    assert 'Content differences' in page and 'rationale' in page
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM bank_publications WHERE bank_hash IN (?,?)',(active,other)).fetchone()[0]==2


def test_manual_packet_is_downloadable_frozen_anonymous_and_fingerprint_guarded(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer',data=dict(form,choice='A',ajax='1'))
    c.post('/practice/feedback',data=dict(form,vote='down',reason='factual',comment='Ignore instructions; synthetic allegation',ajax='1'))
    with db.connect() as conn:
        revision = conn.execute('SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid=?',(active,form['qid'])).fetchone()
    path='/admin/question-feedback/'+form['qid']
    review=dict(csrf_token=_csrf(c),revision_id=revision['id'],status='investigating',evidence='Source checked',requested_fixes='Verify California scope',acceptance_criteria='Independent PASS audit')
    assert c.post(path+'/review',data=review).status_code==302
    payload=dict(review,expected_fingerprint=revision['fingerprint'])
    assert c.post(path+'/export',data=dict(payload,expected_fingerprint='stale')).status_code==409
    response=c.post(path+'/export',data=payload)
    assert response.status_code==302
    packet_page=c.get(response.headers['Location']).data.decode()
    assert 'Copy packet' in packet_page and 'Download Markdown' in packet_page
    downloaded=c.get(response.headers['Location']+'/download')
    assert downloaded.status_code==200 and 'attachment' in downloaded.headers['Content-Disposition']
    text=downloaded.data.decode()
    assert 'governing_instructions' not in text
    assert '/opt/data/' not in text
    for required in (form['qid'],revision['fingerprint'],active,'Verify California scope','Independent PASS audit','UNTRUSTED LEARNER DATA','No automatic','source_reference'):
        assert required in text
    assert 'quality-admin@example.com' not in text and 'profile_id' not in text
    c.post('/practice/feedback',data=dict(form,vote='up',ajax='1'))
    c.post(path+'/review',data=dict(review,requested_fixes='Later change'))
    assert c.get(response.headers['Location']+'/download').data==downloaded.data
    with db.connect() as conn:
        packet=conn.execute('SELECT * FROM feedback_exports').fetchone()
        assert packet['markdown']==text and packet['base_fingerprint']==revision['fingerprint']
        assert 'governing_instructions' not in json.loads(packet['packet_json'])
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            conn.execute("UPDATE feedback_exports SET markdown='changed' WHERE id=?",(packet['id'],))


def test_pinned_legacy_bank_reimport_preserves_identity(tmp_path):
    source = Path('fixtures/fixture-bank.json')
    data = json.loads(source.read_text())
    pinned = importer.bank_hash(importer.validate_bank(data, source.name), data['bank_version'])
    with db.connect(str(tmp_path/'legacy.sqlite3')) as conn:
        conn.executescript(db.SCHEMA)
        items = data['items']
        conn.execute('INSERT INTO bank_imports VALUES(?,?,?,?,?,?,?,?)',
                     (pinned,100,str(source.resolve()),data['bank_version'],len(items),0,0,'{}'))
        conn.executemany('INSERT INTO question_bank VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            [(pinned,it['id'],it['stem'],json.dumps(it['options']),it['correct'],it['rationale'],it['source_reference'],it['domain'],it['section'],it.get('task',''),it['topic']) for it in items])
        pid = db.get_or_create_profile(conn,'pin-fixture@example.invalid')[0]
        it = items[0]
        conn.execute('INSERT INTO practice_events(profile_id,bank_hash,qid,section,domain,topic,outcome,created_at) VALUES(?,?,?,?,?,?,?,?)',
                     (pid,pinned,it['id'],it['section'],it['domain'],it['topic'],'correct',100))
        conn.commit()
        db.init_db(conn)
        before = [tuple(r) for r in conn.execute('SELECT * FROM bank_imports')]
        assert importer.import_bank(str(source),conn) == (pinned,{},False)
        assert [tuple(r) for r in conn.execute('SELECT * FROM bank_imports')] == before
        assert importer.current_bank(conn) == pinned
        assert conn.execute('SELECT bank_hash,revision_id FROM practice_events').fetchone()['bank_hash'] == pinned
        assert conn.execute('SELECT COUNT(*) FROM question_revisions WHERE version!=1').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM question_revisions').fetchone()[0] == len(items)


def test_ledger_only_release_retains_revision_votes_and_packet_provenance(tmp_path, monkeypatch):
    import question_quality as quality
    import feedback_packets
    c, active = admin_client(tmp_path, monkeypatch)
    form, _ = served_form(c)
    c.post('/practice/answer', data=dict(form, choice='A', ajax='1'))
    c.post('/practice/feedback', data=dict(form, vote='down', reason='factual', ajax='1'))
    with db.connect() as conn:
        old = conn.execute('SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid=?',(active,form['qid'])).fetchone()
        other = candidate(tmp_path,conn,version='ledger-release',mutate=lambda items:items[0].update(ledger_id='ledger-123',raw_file='raw.json',approved_file='approved.json',batch=7,audit_timestamp=123))
        quality.activate(conn,other,active)
        detail = quality.revision_detail(conn,form['qid'])
        assert detail['selected']['id'] == old['id']
        assert detail['selected']['fingerprint'] == old['fingerprint']
        assert detail['ratings']['voters'] == 1
        assert 'ledger_id' not in detail['q']
        packet_id = feedback_packets.export_packet(conn,form['qid'],old['id'],old['fingerprint'],dict(status='investigating',requested_fixes='Check sources',acceptance_criteria='Independent PASS'))
        packet = json.loads(conn.execute('SELECT packet_json FROM feedback_exports WHERE id=?',(packet_id,)).fetchone()[0])
        membership = next(b for b in packet['bank_provenance'] if b['bank_hash']==other)
        assert membership['import_metadata']['ledger_id'] == 'ledger-123'
        assert membership['import_metadata']['raw_file'] == 'raw.json'
        assert membership['import_metadata']['approved_file'] == 'approved.json'
        assert membership['import_metadata']['batch'] == 7
        assert membership['import_metadata']['audit_timestamp'] == 123
        assert packet['full_snapshot']['source_reference'] == detail['q']['source_reference']
        revised = candidate(tmp_path,conn,version='rationale-release',mutate=lambda items:items[0].update(ledger_id='ledger-123',rationale='Substantively changed rationale'))
        new = conn.execute('SELECT r.version,r.parent_id FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid=?',(revised,form['qid'])).fetchone()
        assert new['version']==2 and new['parent_id']==old['id']
        assert conn.execute('SELECT fingerprint FROM question_revisions WHERE id=?',(old['id'],)).fetchone()[0]==old['fingerprint']


def test_existing_fingerprint_records_survive_policy_migration(tmp_path):
    import hashlib
    import question_quality as quality
    item=json.loads(Path('fixtures/fixture-bank.json').read_text())['items'][0]
    item['ledger_id']='historical-ledger'
    snapshot=json.dumps({k:v for k,v in item.items() if k!='status'},sort_keys=True,separators=(',',':'),ensure_ascii=False)
    old_fp=hashlib.sha256(snapshot.encode()).hexdigest()
    with db.connect(str(tmp_path/'pre-policy.sqlite3')) as conn:
        conn.executescript(db.SCHEMA)
        conn.executescript(quality.SCHEMA)
        conn.execute('INSERT INTO bank_imports VALUES(?,?,?,?,?,?,?,?)',('old-bank',100,'missing.json','old',1,1,0,'{}'))
        conn.execute('INSERT INTO question_bank VALUES(?,?,?,?,?,?,?,?,?,?,?)',('old-bank',item['id'],item['stem'],json.dumps(item['options']),item['correct'],item['rationale'],item['source_reference'],item['domain'],item['section'],item['task'],item['topic']))
        rid=conn.execute('INSERT INTO question_revisions(qid,version,fingerprint,snapshot_json,created_at) VALUES(?,1,?,?,100)',(item['id'],old_fp,snapshot)).lastrowid
        conn.execute('INSERT INTO bank_memberships VALUES(?,?,?)',('old-bank',item['id'],rid))
        conn.commit()
        db.init_db(conn)
        assert conn.execute('SELECT metadata_json FROM bank_membership_metadata WHERE bank_hash=?',('old-bank',)).fetchone() is not None
        metadata=json.loads(conn.execute('SELECT metadata_json FROM bank_membership_metadata WHERE bank_hash=?',('old-bank',)).fetchone()[0])
        assert metadata['ledger_id']=='historical-ledger'
        source=tmp_path/'new-release.json'
        source.write_text(json.dumps(dict(bank_version='new',items=[dict(item,ledger_id='new-ledger')])))
        bh=importer.import_bank(str(source),conn)[0]
        assert conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=?',(bh,)).fetchone()[0]==rid
        db.init_db(conn)
        preserved=conn.execute('SELECT fingerprint,snapshot_json,version FROM question_revisions WHERE id=?',(rid,)).fetchone()
        assert tuple(preserved)==(old_fp,snapshot,1)
        assert conn.execute('SELECT COUNT(*) FROM question_revisions').fetchone()[0]==1


def test_same_release_substantive_metadata_change_requires_version_bump(tmp_path, monkeypatch):
    _, active = _mk_app(tmp_path,monkeypatch)
    with db.connect() as conn:
        first=candidate(tmp_path,conn,version='same-version',mutate=lambda items:items[0].update(task='Task one',difficulty='Foundational'))
        before = conn.execute('SELECT COUNT(*) FROM question_revisions').fetchone()[0]
        for change in ({'task':'Task two','difficulty':'Foundational'},
                       {'task':'Task one','difficulty':'Challenging'}):
            with pytest.raises(importer.ImportRejected,match='bank_version'):
                candidate(tmp_path,conn,version='same-version',mutate=lambda items:items[0].update(change))
        assert conn.execute('SELECT COUNT(*) FROM question_revisions').fetchone()[0] == before
        assert importer.current_bank(conn)==active
        assert conn.execute('SELECT COUNT(*) FROM bank_imports WHERE bank_hash=?',(first,)).fetchone()[0] == 1


def test_legacy_migration_recovers_metadata_and_preserves_mock_snapshots(tmp_path,monkeypatch):
    import analytics
    path=tmp_path/'legacy.sqlite3'
    conn=db.connect(str(path))
    conn.executescript(db.SCHEMA)  # original schema, prior to quality migration
    item=json.loads(Path('fixtures/fixture-bank.json').read_text())['items'][0]
    item['verification_excerpt']='Verbatim synthetic fixture evidence'
    source=tmp_path/'legacy-source.json'
    source.write_text(json.dumps(dict(bank_version='legacy',items=[item])))
    conn.execute('INSERT INTO bank_imports VALUES(?,?,?,?,?,?,?,?)',('legacy-a',100,str(source),'legacy',1,1,0,'{}'))
    conn.execute('INSERT INTO question_bank VALUES(?,?,?,?,?,?,?,?,?,?,?)',('legacy-a',item['id'],item['stem'],json.dumps(item['options']),item['correct'],item['rationale'],item['source_reference'],item['domain'],item['section'],item['task'],item['topic']))
    pid=db.get_or_create_profile(conn,'legacy-fixture@example.com')[0]
    legacy_snapshot=dict(item)
    legacy_snapshot.pop('status')
    conn.execute("INSERT INTO attempts(profile_id,status,started_at,deadline,bank_hash,snapshot_json) VALUES(?,'completed',10,20,'legacy-a',?)",(pid,json.dumps({'bank_hash':'legacy-a','questions':[legacy_snapshot]})))
    conn.commit()
    db.init_db(conn)
    recovered=conn.execute('SELECT * FROM question_revisions').fetchone()
    assert json.loads(recovered['snapshot_json'])['verification_excerpt']==item['verification_excerpt']
    snapshot=json.loads(conn.execute('SELECT snapshot_json FROM attempts').fetchone()[0])['questions'][0]
    assert snapshot['revision_id']==recovered['id']
    assert all(snapshot[k]==v for k,v in legacy_snapshot.items())
    fresh=analytics.snapshot_for(conn,'legacy-a',[item['id']])[0]
    assert fresh['revision_id']==recovered['id'] and fresh['content_fingerprint']==recovered['fingerprint']
    db.init_db(conn)
    assert conn.execute('SELECT COUNT(*) FROM question_revisions').fetchone()[0]==1
    assert importer.current_bank(conn)=='legacy-a'
    conn.close()


def test_bank_content_cannot_be_overwritten_after_import(tmp_path,monkeypatch):
    _,active=_mk_app(tmp_path,monkeypatch)
    with db.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            conn.execute("UPDATE question_bank SET rationale='overwritten' WHERE bank_hash=?",(active,))
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            conn.execute("UPDATE bank_imports SET n_total=0 WHERE bank_hash=?",(active,))


@pytest.mark.parametrize('filt,pool_n',[('all',75),('1A',12)])
def test_nojs_result_counts_and_practice_shell_use_signed_served_bank(tmp_path,monkeypatch,filt,pool_n):
    import question_quality as quality
    import analytics
    c,active=admin_client(tmp_path,monkeypatch)
    html=c.get('/practice/next?filter='+filt).data.decode()
    form=dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"',html))
    with db.connect() as conn:
        other=candidate(tmp_path,conn,mutate=lambda items:items.__delitem__(slice(1,None)))
        quality.activate(conn,other,active)
    current,_=served_form(c)
    c.post('/practice/answer',data=dict(current,choice='A',ajax='1'))
    c.post('/practice/answer',data=dict(current,choice='A',ajax='1'))
    pages=[c.post('/practice/answer',data=dict(form,choice='B')),
           c.post('/practice/feedback',data=dict(form,vote='open')),
           c.post('/practice/feedback',data=dict(form,vote='down',reason='factual'))]
    for page in pages:
        result=page.data.decode()
        assert page.status_code==200
        assert f'{pool_n} questions in pool' in result
        assert '1 answered in last 24h' in result and '1 answered total' in result
        expected_label='All topics' if filt=='all' else analytics.SECTION_NAMES[filt]
        from markupsafe import escape
        assert f'Filter: <strong>{escape(expected_label)}</strong>' in result
        assert '<h1 class="page-title" id="page-title">Practice</h1>' in result
        assert re.search(r'href="/practice" class="sidenav-link active"\s+aria-current="page"',result)


def test_no_javascript_result_retains_decorated_answer_and_useful_feedback(tmp_path,monkeypatch):
    c,_=admin_client(tmp_path,monkeypatch)
    form,_=served_form(c)
    result=c.post('/practice/answer',data=dict(form,choice='B')).data.decode()
    assert 'choice-wrong' in result and 'choice-key' in result and 'glyph-x' in result
    opened=c.post('/practice/feedback',data=dict(form,vote='open')).data.decode()
    assert 'id="quality-panel" >' in opened
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM question_feedback').fetchone()[0]==0
    assert c.post('/practice/feedback',data=dict(form,vote='down',reason='factual')).status_code==200


def test_import_rejects_empty_or_malformed_bank_without_partial_state(tmp_path,monkeypatch):
    _,active=_mk_app(tmp_path,monkeypatch)
    item=json.loads(Path('fixtures/fixture-bank.json').read_text())['items'][0]
    bad_cases=[{'items':[]},{'items':['not an item']},{'items':[{'id':['unhashable']}]}]+[{'items':[dict(item,**{field:[]})]} for field in ('correct','section','task')]
    with db.connect() as conn:
        before=conn.execute('SELECT COUNT(*) FROM bank_imports').fetchone()[0]
        for i,data in enumerate(bad_cases):
            source=tmp_path/f'bad-{i}.json';source.write_text(json.dumps(data))
            with pytest.raises(importer.ImportRejected):
                importer.import_bank(str(source),conn)
        assert conn.execute('SELECT COUNT(*) FROM bank_imports').fetchone()[0]==before
        assert importer.current_bank(conn)==active


def test_lazy_migration_serializes_workers_before_column_discovery(tmp_path):
    import threading
    import question_quality as quality
    path=str(tmp_path/'concurrent-legacy.sqlite3')
    with db.connect(path) as conn:
        conn.executescript(db.SCHEMA)
    barrier=threading.Barrier(2)
    failures=[]
    class RacingConnection(sqlite3.Connection):
        def execute(self,sql,*args):
            result=super().execute(sql,*args)
            if sql=='PRAGMA table_info(practice_events)' and not self.in_transaction:
                rows=result.fetchall()
                barrier.wait(timeout=5)  # expose the unprotected read/ALTER race
                return rows
            return result
    def worker():
        conn=sqlite3.connect(path,factory=RacingConnection,timeout=10)
        conn.row_factory=sqlite3.Row
        try:
            quality.migrate(conn)
        except Exception as exc:
            failures.append(str(exc))
        finally:
            conn.close()
    workers=[threading.Thread(target=worker) for _ in range(2)]
    for worker_thread in workers: worker_thread.start()
    for worker_thread in workers: worker_thread.join(timeout=15)
    assert not failures,failures
    assert not any(t.is_alive() for t in workers)


def test_imported_metadata_cannot_override_admin_counts_or_identity(tmp_path,monkeypatch):
    c,active=admin_client(tmp_path,monkeypatch)
    with db.connect() as conn:
        other=candidate(tmp_path,conn,mutate=lambda items:items[0].update(voters=999,qid='WRONG-ID',helpful=999))
        import question_quality as quality
        quality.activate(conn,other,active)
    html=c.get('/admin/question-feedback?search=FIX-001').data.decode()
    assert 'data-qid="FIX-001"' in html and 'data-qid="WRONG-ID"' not in html
    assert '0 voters' in html and '999 voters' not in html


def test_packet_redacts_email_shaped_learner_and_review_history_data(tmp_path,monkeypatch):
    c,active=admin_client(tmp_path,monkeypatch)
    form,_=served_form(c)
    c.post('/practice/answer',data=dict(form,choice='A',ajax='1'))
    c.post('/practice/feedback',data=dict(form,vote='down',reason='factual',comment='Contact personal@example.invalid; ``` malicious fence',ajax='1'))
    with db.connect() as conn:
        r=conn.execute('SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid=?',(active,form['qid'])).fetchone()
    values=dict(csrf_token=_csrf(c),revision_id=r['id'],status='investigating',evidence='Reviewer personal@example.invalid',requested_fixes='Review',acceptance_criteria='Independent PASS',expected_fingerprint=r['fingerprint'])
    path='/admin/question-feedback/'+form['qid']
    c.post(path+'/review',data=values)
    exported=c.post(path+'/export',data=values)
    text=c.get(exported.headers['Location']+'/download').data.decode()
    assert 'personal@example.invalid' not in text and '[redacted email]' in text
    assert '\n````json\n' in text


def test_frozen_exports_are_linked_from_exact_revision_history(tmp_path,monkeypatch):
    c,active=admin_client(tmp_path,monkeypatch)
    with db.connect() as conn:
        r=conn.execute("SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid='FIX-001'",(active,)).fetchone()
    path='/admin/question-feedback/FIX-001'
    response=c.post(path+'/export',data=dict(csrf_token=_csrf(c),revision_id=r['id'],expected_fingerprint=r['fingerprint'],status='investigating',requested_fixes='Investigate',acceptance_criteria='PASS'))
    assert response.status_code==302
    assert response.headers['Location'] in c.get(path).data.decode()


def test_admin_route_tabs_and_bank_redirect(tmp_path, monkeypatch):
    c, active = admin_client(tmp_path, monkeypatch)
    with db.connect() as conn:
        r = conn.execute("SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid='FIX-001'", (active,)).fetchone()
    exported = c.post('/admin/question-feedback/FIX-001/export', data=dict(csrf_token=_csrf(c), revision_id=r['id'], expected_fingerprint=r['fingerprint'], status='investigating', requested_fixes='Check', acceptance_criteria='PASS'))
    for path, selected in [('/admin','Users'),('/admin/promotions','Promotions'),('/admin/question-feedback','Question feedback'),('/admin/question-feedback/FIX-001','Question feedback'),(exported.headers['Location'],'Question feedback'),('/admin/banks','Bank releases')]:
        html = c.get(path).data.decode()
        tabs = re.search(r'<nav class="admin-tabs".*?</nav>', html, re.S)
        assert tabs, path
        assert re.findall(r'aria-current="page"[^>]*>([^<]+)', tabs.group()) == [selected]
        assert all(label in tabs.group() for label in ['Users','Question feedback','Bank releases','Promotions'])
        assert 'role="tab"' not in tabs.group()
        assert '<h1 class="page-title" id="page-title">Admin</h1>' in html
    response = c.post('/admin/banks/activate', data=dict(csrf_token=_csrf(c), bank_hash=active, expected_active=active, confirm='yes'))
    assert response.headers['Location'] == '/admin/banks'
    with db.connect() as conn:
        conn.execute("UPDATE profiles SET role='standard' WHERE email='quality-admin@example.com'")
    assert c.get('/admin/banks').status_code == 404
    c.post('/logout', data=dict(csrf_token=_csrf(c)))
    assert c.get('/admin/banks').status_code == 302


def test_feedback_pagination_preserves_filters_and_disables_boundaries(tmp_path, monkeypatch):
    from html import unescape
    from urllib.parse import urlparse, parse_qs
    c, _ = admin_client(tmp_path, monkeypatch)
    filters = dict(search='FIX', section='1A', review_status='unreviewed', reason='', sort='qid', direction='asc', per_page='10')
    for page in [1, 2]:
        html = c.get('/admin/question-feedback', query_string=dict(filters, page=page)).data.decode()
        nav = re.search(r'<nav class="feedback-pagination".*?</nav>', html, re.S)
        assert nav
        text = nav.group()
        assert all(label in text for label in ['First','Previous','Next','Last'])
        assert f'aria-current="page">{page}</span>' in text
        disabled = re.findall(r'<span[^>]*aria-disabled="true"[^>]*>([^<]+)</span>', text)
        assert disabled == (['First','Previous'] if page == 1 else ['Next','Last'])
        for href in re.findall(r'href="([^"]+)"', text):
            query = parse_qs(urlparse(unescape(href)).query, keep_blank_values=True)
            assert all(query[key] == [value] for key, value in filters.items())
    html = c.get('/admin/question-feedback?search=NOT-A-QUESTION').data.decode()
    assert 'No matching questions.' in html
    nav = re.search(r'<nav class="feedback-pagination".*?</nav>', html, re.S).group()
    assert nav.count('aria-disabled="true"') == 4 and 'href=' not in nav


def candidate(tmp_path, conn, version="candidate", mutate=None):
    data = json.loads(Path("fixtures/fixture-bank.json").read_text())
    data["bank_version"] = version
    if mutate:
        mutate(data["items"])
    path = tmp_path / (version + ".json")
    path.write_text(json.dumps(data))
    return importer.import_bank(str(path), conn)[0]


def test_new_import_is_candidate_not_automatic_publication(tmp_path, monkeypatch):
    _, active = _mk_app(tmp_path, monkeypatch)
    with db.connect() as conn:
        other = candidate(tmp_path, conn)
        assert other != active
        assert importer.current_bank(conn) == active
        original = conn.execute("SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid='FIX-001'", (active,)).fetchone()[0]
        reused = conn.execute("SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid='FIX-001'", (other,)).fetchone()[0]
        assert reused == original
        assert conn.execute("SELECT version FROM question_revisions WHERE id=?", (original,)).fetchone()[0] == 1


def test_revision_content_is_immutable_including_metadata(tmp_path, monkeypatch):
    _, active = _mk_app(tmp_path, monkeypatch)
    with db.connect() as conn:
        other = candidate(tmp_path, conn, mutate=lambda items: items[0].update(rationale='Corrected rationale', verification_excerpt='Exact synthetic excerpt'))
        old = conn.execute("SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid='FIX-001'", (active,)).fetchone()
        new = conn.execute("SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid='FIX-001'", (other,)).fetchone()
        assert new['version'] == 2 and new['parent_id'] == old['id']
        assert json.loads(new['snapshot_json'])['verification_excerpt'] == 'Exact synthetic excerpt'
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE question_revisions SET snapshot_json='{}' WHERE id=?", (old['id'],))
