"""Owner-authorized free pool: fixture banks only, no source mutations."""
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import analytics
import db
import pytest
import test_app
from test_app import _mk_app, _signup


def _release(tmp_path, version, flags=(), mutate=None):
    """A synthetic secondary release over the fixture bank, optionally with
    per-item ``free`` flags (the same shape the real releases carry)."""
    import json
    data = json.loads((Path(test_app.WEBAPP) / 'fixtures' / 'fixture-bank.json').read_text())
    data['bank_version'] = version
    if mutate:
        mutate(data['items'])
    flagged = set(flags)
    for item in data['items']:
        if item['id'] in flagged:
            item['free'] = 1
    path = tmp_path / f'{version}.json'
    path.write_text(json.dumps(data))
    return str(path)


def _derived_from_db(conn, bank_hash):
    """The historical rule: first MIN_SAMPLE QIDs, lexicographic, per section."""
    return frozenset(r['qid'] for section in analytics.SECTIONS for r in conn.execute(
        'SELECT qid FROM question_bank WHERE bank_hash=? AND section=? ORDER BY qid LIMIT ?',
        (bank_hash, section, analytics.MIN_SAMPLE)))


def _section_last_sample(conn, bank_hash):
    """Alternative sample: the LAST MIN_SAMPLE QIDs per section (differs from derived)."""
    by_section = defaultdict(list)
    for r in conn.execute('SELECT qid, section FROM question_bank WHERE bank_hash=?', (bank_hash,)):
        by_section[r['section']].append(r['qid'])
    return frozenset(q for s in analytics.SECTIONS
                     for q in sorted(by_section[s])[-analytics.MIN_SAMPLE:])


def _events(conn, bank_hash, rows, pairs, first_created_at=1):
    for i, (qid, outcome) in enumerate(pairs):
        q = rows[qid]
        conn.execute(
            'INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,'
            'selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (1, bank_hash, qid, q['section'], q['domain'], q['topic'], outcome,
             'A' if outcome != 'skipped' else None, first_created_at + i))
    conn.commit()


def test_free_dashboard_onboards_before_sample_completion(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='welcome@example.com')
    import app
    def forbidden(*args, **kwargs):
        pytest.fail('Incomplete free dashboard computed full metrics')
    monkeypatch.setattr(app.dash_mod, 'dashboard', forbidden)
    html = client.get('/app').data.decode()
    assert 'Welcome to your free account' in html
    assert '0 of 30 questions answered' in html
    assert 'Start practice' in html
    assert 'free-overview' not in html
    assert 'Exam readiness' not in html


@pytest.mark.parametrize('count', [0, 1, 29, 30])
def test_free_dashboard_distinct_answers_and_overview(tmp_path, monkeypatch, count):
    from free_tier import free_qids, sample_progress
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='sample-progress@example.com')
    with db.connect() as conn:
        qids = sorted(free_qids(conn, bank))
        rows = {r['qid']: r for r in conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (bank,))}
        def event(qid, outcome, pid=1):
            q = rows[qid]
            conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                         (pid,bank,qid,q['section'],q['domain'],q['topic'],outcome,'A' if outcome != 'skipped' else None,1))
        for i, qid in enumerate(qids[:count]):
            event(qid, 'correct' if i % 2 else 'incorrect')
            event(qid, 'incorrect')  # repeats do not advance completion
        for qid in qids[count:]:
            event(qid, 'skipped')
        outside = next(q for q in rows if q not in qids)
        event(outside, 'correct')
        conn.commit()
        progress = sample_progress(conn, 1, bank)
        assert progress['answered'] == count
        assert progress['complete'] == (count == 30)
        if count == 30:
            assert sum(s['answered'] for s in progress['sections']) == 60
            assert sum(s['correct'] for s in progress['sections']) == 15
        else:
            assert progress['sections'] == []
        assert sample_progress(conn, 999, bank)['answered'] == 0
        assert sample_progress(conn, 1, 'inactive-bank')['answered'] == 0
    html = client.get('/app').data.decode()
    assert f'{count} of 30 questions answered' in html
    assert ('id="free-overview"' in html) == (count == 30)
    assert ('Strengths and focus' in html) == (count == 30)
    assert 'Exam readiness' not in html
    if count == 30:
        assert 'not an exam readiness assessment or a pass prediction' in html
        assert html.count('class="free-section"') == 6
        # The cap card replaces the old repeat-access welcome note.
        for text in ('Free sample complete', "You've completed your free sample",
                     'Upgrade to full access'):
            assert text in html
        assert 'Continuing practice repeats this same sample' not in html
        assert html.count('class="free-secondary-button"') == 0
        for section in analytics.SECTIONS:
            assert f'href="/practice/next?filter={section}"' not in html
    assert b'upgrade-dialog' in client.get('/analytics').data
    assert b'upgrade-dialog' in client.get('/mock').data


def test_upgrade_owner_copy_and_safe_return(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='return@example.com')
    html = client.get('/analytics', headers={'Referer': 'http://localhost/practice?filter=1B'}).data.decode()
    assert 'href="/practice?filter=1B"' in html
    assert '>Go Back</button>' in html
    assert '>Upgrade Now</a>' in html
    assert 'See upgrade options' not in html and 'Back to dashboard' not in html and 'Not now' not in html
    for text in [
        'Mock Exam and Analytics are part of full access',
        'Full access adds three things to your plan:',
        'The complete question bank, not just the fixed sample.',
        "Analytics by topic; see exactly where you&#39;re dropping points, and whether it&#39;s improving.",
        'Timed mock exams; rehearse under real time pressure to practice pacing.',
        'Nothing comes off your plan. Your dashboard, your sample questions, your answers, and your exam history stay exactly as they are.',
    ]:
        assert text.replace('&#39;', "'") in html
    assert '<ul' in html and html.count('<li class="upgrade-benefit">') == 3
    for referrer in ['https://evil.example/practice', 'http://localhost/analytics', 'http://localhost/mock/1', 'http://localhost/results/1', 'http://localhost//evil.example', 'http://localhost/logout', '']:
        html = client.get('/analytics', headers={'Referer': referrer}).data.decode()
        assert 'id="upgrade-back" data-return-url="/app"' in html
    html = client.get('/analytics', headers={'X-Script-Name':'/lcsw', 'Referer':'http://localhost/lcsw/practice?filter=2A&x=1'}).data.decode()
    assert 'id="upgrade-back" data-return-url="/lcsw/practice?filter=2A&amp;x=1"' in html
    html = client.get('/analytics', headers={'X-Script-Name':'/lcsw', 'Referer':'http://localhost/practice'}).data.decode()
    assert 'id="upgrade-back" data-return-url="/lcsw/app"' in html


def test_upgrade_back_is_button_with_nojs_link(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='back-button@example.com')
    html = client.get('/analytics', headers={'Referer': 'http://localhost/practice?filter=1B'}).text
    assert '<button type="button" id="upgrade-back"' in html
    assert 'id="upgrade-back-fallback" href="/practice?filter=1B"' in html


def test_upgrade_return_behind_https_proxy(tmp_path, monkeypatch):
    """Checked-in staging base + HTTP upstream: forwarded headers are not trusted."""
    import app
    monkeypatch.setenv('LCSWBASE_URL', 'https://stage1.clickcert.org')
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='proxy-return@example.com')
    headers = {'Host': 'stage1.clickcert.org', 'X-Forwarded-Proto': 'https',
               'Referer': 'https://stage1.clickcert.org/practice?filter=1B&from=public'}
    # Confirm the actual middleware does NOT promote the forwarded scheme.
    with app.app.test_request_context('/analytics', headers=headers):
        assert app.request.host_url == 'http://stage1.clickcert.org/'
        assert app.request.referrer == headers['Referer']
    # Use a signed synthetic fixture session, not a public account.
    cookie = client.get_cookie('session').value
    client.set_cookie('session', cookie, domain='stage1.clickcert.org')
    response = client.get('/analytics', headers=headers)
    assert response.status_code == 200
    assert 'id="upgrade-back" data-return-url="/practice?filter=1B&amp;from=public"' in response.text


def test_public_return_rejects_hostile_referrers_and_forwarded_spoofing(monkeypatch):
    import app
    monkeypatch.setenv('LCSWBASE_URL', 'https://stage1.clickcert.org')
    for mount in ('', '/lcsw'):
        headers = {'Host': 'stage1.clickcert.org', 'X-Script-Name': mount,
                   'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'evil.example'}
        for referrer in ('', '//evil.example/practice', 'https://evil.example/practice',
                         'https://stage1.clickcert.org.evil.example/practice',
                         'https://stage1.clickcert.org:444/practice',
                         'https://evil@stage1.clickcert.org/practice',
                         'http://stage1.clickcert.org/practice',
                         *('https://stage1.clickcert.org' + mount + path for path in (
                             '/analytics', '/mock/1', '/results/1', '/history', '/logout',
                             '//evil.example', '/%2f%2fevil.example', '/practice%5cevil',
                             '/practice?x=%0d%0aLocation:evil', '/practice?x=%5c'))):
            headers['Referer'] = referrer
            with app.app.test_request_context('/analytics?next=https://evil.example', headers=headers,
                                              environ_overrides={'SCRIPT_NAME': mount}):
                assert app._upgrade_return_url() == mount + '/app', referrer
        headers['Referer'] = 'https://stage1.clickcert.org' + mount + '/options?tab=profile&x=1'
        with app.app.test_request_context('/analytics', headers=headers, environ_overrides={'SCRIPT_NAME': mount}):
            assert app._upgrade_return_url() == mount + '/options?tab=profile&x=1'
    # Forwarded scheme/host alone cannot make an attacker origin trusted.
    monkeypatch.delenv('LCSWBASE_URL')
    with app.app.test_request_context('/analytics', headers={
            'Referer': 'https://evil.example/practice', 'X-Forwarded-Proto': 'https',
            'X-Forwarded-Host': 'evil.example'}):
        assert app._upgrade_return_url() == '/app'


def test_views_do_not_complete_and_bank_activation_preserves_cross_bank_credit(tmp_path, monkeypatch):
    """Views never advance the sample. Activation preserves earned credit when
    the question's content is identical in both banks (the owner premised that
    saved history survives a bank change); the short re-release reuses the same
    immutable revision, so the answer carries over instead of resetting."""
    import json
    from pathlib import Path
    import importer
    from free_tier import free_qids, sample_progress
    from test_app import _answer_form
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='views@example.com')
    with db.connect() as conn:
        qid = sorted(free_qids(conn, bank))[0]
    payload = _answer_form(client, qid, 'A')
    assert client.post('/practice/view', data=payload).status_code == 200
    with db.connect() as conn:
        assert sample_progress(conn, 1, bank)['answered'] == 0
    assert client.post('/practice/answer', data=payload).status_code == 200
    with db.connect() as conn:
        assert sample_progress(conn, 1, bank)['answered'] == 1
        fixture = json.loads(Path('fixtures/fixture-bank.json').read_text())
        fixture['bank_version'] = 'FIXTURE-FREE-SHORT'
        fixture['items'] = [q for q in fixture['items'] if q['id'] == qid]
        short = tmp_path / 'short-bank.json'
        short.write_text(json.dumps(fixture))
        new_bank, _, _ = importer.import_bank(str(short), conn)
        import question_quality
        question_quality.activate(conn, new_bank, bank)
        # Identical content -> same revision in both banks -> credit survives.
        assert sample_progress(conn, 1, new_bank)['answered'] == 1
        q = fixture['items'][0]
        conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                     (1,new_bank,qid,q['section'],q['domain'],q['topic'],'incorrect','B',2))
        conn.commit()
        progress = sample_progress(conn, 1, new_bank)
        assert progress['answered'] == progress['available'] == 1
        assert not progress['complete'] and progress['sections'] == []
    html = client.get('/app').data.decode()
    assert '1 of 30 questions answered' in html
    assert 'Only 1 of 30 sample questions are available' in html
    assert 'id="free-overview"' not in html


def test_free_progress_isolated_between_real_fixture_profiles(tmp_path, monkeypatch):
    from free_tier import sample_progress
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='first-progress@example.com')
    other = client.application.test_client()
    _signup(other, email='second-progress@example.com')
    form = dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"', other.get('/practice/next').data.decode()))
    assert other.post('/practice/answer', data=dict(form, choice='B', ajax='1')).status_code == 200
    with db.connect() as conn:
        assert sample_progress(conn, 1, bank)['answered'] == 0
        assert sample_progress(conn, 2, bank)['answered'] == 1
    assert b'0 of 30 questions answered' in client.get('/app').data
    assert b'1 of 30 questions answered' in other.get('/app').data


def test_free_dashboard_no_bank_is_not_complete(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(client, email='no-sample@example.com')
    html = client.get('/app').data.decode()
    assert 'Only 0 of 30 sample questions are available' in html
    assert '0 of 30 questions answered' in html
    assert 'id="free-overview"' not in html


def test_free_practice_is_fixed_minimum_per_official_section(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='free-pool@example.com')
    import app
    conn = db.connect()
    expected = set()
    for section in analytics.SECTIONS:
        expected.update(r['qid'] for r in conn.execute(
            'SELECT qid FROM question_bank WHERE bank_hash=? AND section=? ORDER BY qid LIMIT ?',
            (bank, section, analytics.MIN_SAMPLE)))
    counts = Counter()
    with app.app.test_request_context():
        for section in analytics.SECTIONS:
            for _ in range(35):
                q, _, n = app.eligible_question(conn, 1, bank, section)
                assert n == analytics.MIN_SAMPLE
                assert q['qid'] in expected
                counts[section] += 1
    assert set(counts) == set(analytics.SECTIONS)
    assert len(expected) == analytics.MIN_SAMPLE * len(analytics.SECTIONS)
    html = client.get('/practice').data.decode()
    assert '30' in html
    assert 'Free practice' in html
    conn.close()


def test_locked_routes_do_not_serve_or_mutate_paid_content(tmp_path, monkeypatch):
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='locked@example.com')
    from test_app import _csrf, _answer_form
    conn = db.connect()
    qid = conn.execute('SELECT qid FROM question_bank WHERE bank_hash=? AND section=? ORDER BY qid DESC LIMIT 1', (bank, '1A')).fetchone()['qid']
    payload = _answer_form(client, qid, 'A')
    for path in ['/analytics', '/mock', '/history', '/results/123', '/mock/123']:
        result = client.get(path)
        assert result.status_code == 200
        assert b'upgrade-dialog' in result.data, path
        assert b'Paid preview' in result.data
    for path in ['/practice/answer', '/practice/view', '/practice/skip', '/practice/feedback']:
        assert client.post(path, data=payload).status_code == 403, path
    for path in ['/mock/start', '/mock/123/view', '/mock/123/flag', '/mock/123/answer', '/mock/123/submit']:
        assert client.post(path, data={'csrf_token': _csrf(client)}).status_code == 403, path
        assert client.post(path).status_code == 400, path
    assert conn.execute('SELECT COUNT(*) FROM practice_events').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM attempts').fetchone()[0] == 0
    # The same live session unlocks on the next request, without relogin.
    db.set_subscription_active(conn, 1, True)
    assert b'upgrade-dialog' not in client.get('/analytics').data
    assert client.post('/practice/answer', data=payload).status_code == 200
    conn.close()


def test_restriction_preserves_active_attempt_and_history(tmp_path, monkeypatch):
    from test_app import _signup_paid, _csrf
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup_paid(client, email='preserved@example.com')
    client.post('/mock/start', data={'csrf_token': _csrf(client)})
    conn = db.connect()
    attempt = conn.execute('SELECT * FROM attempts').fetchone()
    aid = attempt['id']
    before = tuple(attempt)
    items = [tuple(r) for r in conn.execute('SELECT * FROM attempt_items')]
    db.set_subscription_active(conn, 1, False)
    for path in ['/app', '/practice', '/practice/next', '/analytics', '/history', f'/mock/{aid}', f'/results/{aid}']:
        response = client.get(path)
        assert response.status_code == 200
    for suffix in ['answer', 'flag', 'view', 'submit']:
        assert client.post(f'/mock/{aid}/{suffix}', data={'csrf_token': _csrf(client)}).status_code == 403
    assert tuple(conn.execute('SELECT * FROM attempts').fetchone()) == before
    assert [tuple(r) for r in conn.execute('SELECT * FROM attempt_items')] == items
    db.set_subscription_active(conn, 1, True)
    assert b'upgrade-dialog' not in client.get(f'/mock/{aid}').data
    assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.close()


def test_free_pool_exhaustion_completes_and_caps_repeats(tmp_path, monkeypatch):
    """The fixed sample is exactly five distinct QIDs per official section;
    serving exhausts the sample before repeating. Once all 30 are answered
    the v1.7.8 cap refuses further free practice and repeats do not write."""
    import dashboard_metrics as dm
    from free_tier import free_qids
    from test_app import _answer_form, _csrf
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='coverage@example.com')
    conn = db.connect()
    allowed = free_qids(conn, bank)
    seen = set()
    previous = None
    for i in range(len(allowed)):
        page = client.get('/practice/next', query_string={'last': previous or ''})
        form = dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"', page.data.decode()))
        qid = form['qid']
        assert qid in allowed and qid not in seen
        seen.add(qid)
        assert client.post('/practice/answer', data=dict(form, choice='A', ajax='1')).status_code == 200
        previous = qid
    assert seen == allowed
    assert len(allowed) == 30
    # The fixed sample is exactly five distinct QIDs per official section.
    for section in analytics.SECTIONS:
        qids = {row['qid'] for row in conn.execute(
            'SELECT qid FROM question_bank WHERE bank_hash=? AND section=?',
            (bank, section))}
        assert len(qids & allowed) == analytics.MIN_SAMPLE, section
    # v1.7.8 cap: the sample is complete, so repeats and further initiation
    # are denied and nothing else is written or served.
    again = client.get('/practice/next', query_string={'last': previous or ''})
    assert again.status_code == 200
    assert 'name="qid"' not in again.data.decode()
    assert client.post('/practice/answer', data=dict(
        _answer_form(client, sorted(allowed)[0], 'B'),
        csrf_token=_csrf(client))).status_code == 403
    assert conn.execute('SELECT COUNT(*) FROM practice_events WHERE profile_id=1').fetchone()[0] == 30
    assert conn.execute('SELECT COUNT(DISTINCT qid) FROM practice_events WHERE profile_id=1').fetchone()[0] == 30
    summary = dm.practice_summary(conn, 1, bank)
    assert all(summary['by_section'][s]['answered'] >= analytics.MIN_SAMPLE for s in analytics.SECTIONS)
    assert all(summary['by_section'][s]['sufficient'] for s in analytics.SECTIONS)
    conn.close()


@pytest.mark.parametrize('source', ['payment', 'promo', 'admin'])
def test_entitlement_sources_unlock_existing_session(tmp_path, monkeypatch, source):
    import app
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='entitlement@example.com')
    assert b'upgrade-dialog' in client.get('/analytics').data
    with db.connect() as conn:
        if source == 'payment':
            db.create_pending_purchase(conn, 1, 'fixture-checkout')
            assert b'upgrade-dialog' in client.get('/analytics').data
            db.mark_purchase_paid(conn, 'fixture-checkout')
            # Purchase is independently sufficient, even with the display flag off.
            db.set_subscription_active(conn, 1, False)
        elif source == 'promo':
            import secrets
            code = secrets.token_hex(12)
            assert db.create_promo_code(conn, code, 1)[0] == 'ok'
            assert db.redeem_promo_code(conn, code, 1)[0] == 'ok'
        else:
            db.set_subscription_active(conn, 1, True)
        assert app._has_paid_access(conn, 1)
    assert b'upgrade-dialog' not in client.get('/analytics').data
    assert b'upgrade-dialog' not in client.get('/mock').data


def test_preview_never_computes_or_renders_paid_payload(tmp_path, monkeypatch):
    import app
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='no-payload@example.com')
    def forbidden(*args, **kwargs):
        pytest.fail('A free preview invoked paid data computation')
    monkeypatch.setattr(app.dash_mod, 'dashboard', forbidden)
    monkeypatch.setattr(app.analytics, 'select_mock_questions', forbidden)
    for path in ['/analytics', '/mock', '/mock/999', '/results/999', '/history']:
        response = client.get(path)
        assert response.status_code == 200
        assert b'upgrade-dialog' in response.data
        assert b'snapshot_json' not in response.data
        assert b'FIX-001' not in response.data
        assert b'illustrative' in response.data.lower()


def test_declared_free_flag_overrides_derived_rule(tmp_path, monkeypatch):
    """A bank that declares ``free`` flags is the authority for its sample;
    a bank without flags keeps the historical derived rule."""
    from free_tier import free_qids
    import json
    import importer
    import app as app_mod
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='flag-wins@example.com')
    with db.connect() as conn:
        derived = _derived_from_db(conn, bank)
        derived_bank_qids = {r['qid'] for r in conn.execute(
            'SELECT qid FROM question_bank WHERE bank_hash=?', (bank,))}
        alt = _section_last_sample(conn, bank)
        assert alt != derived and alt <= derived_bank_qids
        alt_bank, _, imported = importer.import_bank(_release(tmp_path, 'FLAG-ALT', flags=alt), conn)
        assert imported
        assert free_qids(conn, alt_bank) == alt            # declared flags win
        assert free_qids(conn, alt_bank) != derived
        assert free_qids(conn, bank) == derived            # no flags -> derived rule
        meta = {r['qid']: json.loads(r['metadata_json']) for r in conn.execute(
            'SELECT m.qid, md.metadata_json FROM bank_memberships m '
            'JOIN bank_membership_metadata md ON md.bank_hash=m.bank_hash AND md.qid=m.qid '
            'WHERE m.bank_hash=?', (alt_bank,))}
        assert all(meta[q].get('free') == 1 for q in alt)
        assert all('free' not in meta[q] for q in derived_bank_qids - alt)
        # Free practice serves only the declared sample of that bank.
        with app_mod.app.test_request_context():
            q, _filt, pool_n = app_mod.eligible_question(conn, 1, alt_bank, 'all')
            assert pool_n == len(alt) and q['qid'] in alt
            section = analytics.SECTIONS[0]
            _, _, section_n = app_mod.eligible_question(conn, 1, alt_bank, section)
            meta_section_n = sum(1 for r in conn.execute(
                'SELECT qid FROM question_bank WHERE bank_hash=? AND section=?', (alt_bank, section))
                if r['qid'] in alt)
            assert section_n == meta_section_n


def test_no_flag_bank_keeps_derived_rule_through_reimport_and_flags_agree(tmp_path, monkeypatch):
    """Legacy banks imported before the flag existed stay on the derived rule
    even through a pinned re-import, and a bank flagged with exactly the derived
    sample resolves identically to it (both paths must agree)."""
    import importer
    from free_tier import free_qids
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='legacy-sample@example.com')
    fixture_path = str(Path(test_app.WEBAPP) / 'fixtures' / 'fixture-bank.json')
    with db.connect() as conn:
        derived = _derived_from_db(conn, bank)
        assert conn.execute(
            'SELECT 1 FROM bank_membership_metadata WHERE metadata_json LIKE \'%"free"%\' LIMIT 1'
        ).fetchone() is None                              # legacy bank carries no flags
        assert free_qids(conn, bank) == derived
        again, _, imported = importer.import_bank(fixture_path, conn)
        assert not imported and again == bank             # pinned re-import is a no-op
        assert conn.execute('SELECT COUNT(*) FROM bank_imports').fetchone()[0] == 1
        assert free_qids(conn, bank) == derived
        same, _, imported = importer.import_bank(_release(tmp_path, 'FLAG-SAME', flags=derived), conn)
        assert imported
        assert free_qids(conn, same) == derived           # flag path agrees with the rule


def _section_expectation(rows, pairs):
    answered = {}
    correct = {}
    for qid, outcome in pairs:
        section = rows[qid]['section']
        answered[section] = answered.get(section, 0) + 1
        correct[section] = correct.get(section, 0) + (1 if outcome == 'correct' else 0)
    return {s: (answered[s], correct[s]) for s in answered}


def test_free_completion_and_section_accuracy_survive_bank_flip(tmp_path, monkeypatch):
    """Answered sample items keep their credit when the active bank changes:
    completion and per-section accuracy are rebuilt from revision-identical
    events across banks, at the learner surface too."""
    import importer
    import question_quality
    from free_tier import free_qids, sample_progress
    client, base = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='flip@example.com')
    with db.connect() as conn:
        derived = _derived_from_db(conn, base)
        a = importer.import_bank(_release(tmp_path, 'FLIP-A', flags=derived), conn)[0]
        rows = {r['qid']: r for r in conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (a,))}
        order = sorted(derived)
        pairs = [(qid, 'correct' if i % 2 == 0 else 'incorrect') for i, qid in enumerate(order)]
        _events(conn, a, rows, pairs)
        progress = sample_progress(conn, 1, a)
        expected = _section_expectation(rows, pairs)
        assert progress['complete'] and progress['answered'] == 30
        assert {s['code']: (s['answered'], s['correct']) for s in progress['sections']} == expected
        # The active bank is still `base` (imports never auto-publish); flip to B.
        b = importer.import_bank(_release(tmp_path, 'FLIP-B', flags=derived), conn)[0]
        assert b != a
        base_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.qid=? AND m.bank_hash=?',
                                (order[0], base)).fetchone()[0]
        b_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.qid=? AND m.bank_hash=?',
                             (order[0], b)).fetchone()[0]
        assert b_rev == base_rev                          # same content -> shared revision
        question_quality.activate(conn, b, base)
        assert free_qids(conn, b) == derived
        progress_b = sample_progress(conn, 1, b)
        assert progress_b['complete'] and progress_b['answered'] == 30
        assert {s['code']: (s['answered'], s['correct']) for s in progress_b['sections']} == expected
        # Repeats answered against the new release's own bank are counted too.
        repeat_pairs = [(order[0], 'incorrect')]
        _events(conn, b, rows, repeat_pairs, first_created_at=100)
        expected_after_repeat = _section_expectation(rows, pairs + repeat_pairs)
        progress_b2 = sample_progress(conn, 1, b)
        assert progress_b2['answered'] == 30 and progress_b2['complete']
        assert {s['code']: (s['answered'], s['correct']) for s in progress_b2['sections']} == expected_after_repeat
    html = client.get('/app').data.decode()
    assert '30 of 30 questions answered' in html
    assert 'Free sample complete' in html and 'Upgrade to full access' in html
    assert 'id="free-overview"' in html


def test_revised_sampled_question_does_not_inherit_old_credit(tmp_path, monkeypatch):
    """A revised question is new content: old answers to its previous revision
    give no credit, and only answering the served revision completes it."""
    import importer
    import question_quality
    from free_tier import free_qids, sample_progress
    client, base = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='revised@example.com')
    with db.connect() as conn:
        derived = _derived_from_db(conn, base)
        revised_qid = sorted(derived)[0]

        def mutate(items):
            for item in items:
                if item['id'] == revised_qid:
                    item['rationale'] = item['rationale'] + ' Rationale wording corrected for this release.'

        a = importer.import_bank(_release(tmp_path, 'REV-A', flags=derived), conn)[0]
        rows = {r['qid']: r for r in conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (a,))}
        pairs = [(qid, 'correct' if i % 2 == 0 else 'incorrect') for i, qid in enumerate(sorted(derived))]
        _events(conn, a, rows, pairs)
        assert sample_progress(conn, 1, a)['complete']
        c = importer.import_bank(_release(tmp_path, 'REV-C', flags=derived, mutate=mutate), conn)[0]
        a_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.bank_hash=? AND m.qid=?',
                             (a, revised_qid)).fetchone()[0]
        c_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.bank_hash=? AND m.qid=?',
                             (c, revised_qid)).fetchone()[0]
        assert c_rev != a_rev                             # rationale change is a new revision
        question_quality.activate(conn, c, base)          # the active bank is still `base`
        assert free_qids(conn, c) == derived              # still declared sampled
        progress = sample_progress(conn, 1, c)
        assert progress['available'] == 30 and progress['answered'] == 29
        assert not progress['complete']
        q = {r['qid']: r for r in conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (c,))}[revised_qid]
        conn.execute(
            'INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,'
            'selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (1, c, revised_qid, q['section'], q['domain'], q['topic'], 'incorrect', 'B', 99))
        conn.commit()
        progress = sample_progress(conn, 1, c)
        assert progress['answered'] == 30 and progress['complete']
    html = client.get('/app').data.decode()
    assert '30 of 30 questions answered' in html


def test_paid_metrics_stay_bank_scoped_while_free_credit_survives(tmp_path, monkeypatch):
    """Paid analytics were not made cross-bank: a flip changes nothing there,
    while free sample_progress keeps counting revision-identical history."""
    from test_app import _signup_paid
    import dashboard_metrics as dm
    from free_tier import sample_progress
    client, base = _mk_app(tmp_path, monkeypatch)
    _signup_paid(client, email='paid-scope@example.com')
    import importer
    import question_quality
    with db.connect() as conn:
        derived = _derived_from_db(conn, base)
        b = importer.import_bank(_release(tmp_path, 'SCOPED-B', flags=derived), conn)[0]
        rows = {r['qid']: r for r in conn.execute('SELECT * FROM question_bank WHERE bank_hash=?', (base,))}
        pairs = [(qid, 'correct' if i % 2 else 'incorrect') for i, qid in enumerate(sorted(derived)[:3])]
        _events(conn, base, rows, pairs)
        assert dm.practice_summary(conn, 1, base)['answered'] == 3
        assert sample_progress(conn, 1, base)['answered'] == 3
        question_quality.activate(conn, b, base)
        assert dm.practice_summary(conn, 1, b) is None    # still scoped to the active bank
        assert dm.practice_summary(conn, 1, base)['answered'] == 3
        assert sample_progress(conn, 1, b)['answered'] == 3  # free credit survives the flip


# ------------------------------------------- free sample completion cap (v1.7.8)

def _count_rows(table):
    with db.connect() as conn:
        return conn.execute(f'SELECT COUNT(*) c FROM {table}').fetchone()['c']


def _complete_free_sample(client, bank, letters=None):
    """Finish the whole sample through the real answer route (fixture banks
    only). Returns the ordered sample QIDs."""
    from free_tier import free_qids
    from test_app import _answer_form
    with db.connect() as conn:
        qids = sorted(free_qids(conn, bank))
    for qid in qids:
        letter = (letters or (lambda i: 'A'))(qids.index(qid))
        assert client.post('/practice/answer',
                           data=_answer_form(client, qid, letter)).status_code == 200
    return qids


CAP_CARD_COPY = (
    'Free sample complete',
    '30 of 30 questions answered',
    "You've completed your free sample",
    "You've answered all 30 sample questions. Free practice is now complete. "
    'Upgrade to continue practicing with the full question bank.',
    'Full access includes the complete question bank, Analytics and timed mock exams.',
    'Upgrade to full access',
    'Your answers, section overview and study history stay saved.')


def test_completed_dashboard_shows_cap_card_without_practice_actions(tmp_path, monkeypatch):
    """Owner-approved completion state: the reusable cap card replaces the
    welcome action; strengths/focus stays, every per-section practice action
    goes, and the CTA reads the exact copy with the Settings Subscription
    deeplink."""
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='cap-card@example.com')
    _complete_free_sample(client, bank)
    html = client.get('/app').data.decode()
    for text in CAP_CARD_COPY:
        assert text in html, text
    assert 'href="/options#subscription"' in html
    # Native labelled progress element, not an ARIA-only div.
    marker = html.index('id="cap-sample-progress"')
    assert '<progress' in html[max(0, marker - 30):marker]
    # Overview retained; all six per-section practice actions removed.
    assert 'id="free-overview"' in html
    assert html.count('class="free-section"') == 6
    assert html.count('class="section-status"') == 6
    assert html.count('Sample strength') + html.count('Focus area') == 6
    assert 'free-secondary-button' not in html
    for section in analytics.SECTIONS:
        assert f'href="/practice/next?filter={section}"' not in html
    # Superseded repeat-access affordances are gone with the welcome card.
    assert 'Continuing practice repeats this same sample' not in html
    assert 'Welcome to your free account' not in html
    assert 'Start practice' not in html and 'Continue practice' not in html


def test_completed_practice_page_replaces_chooser_with_cap_card_and_summary(tmp_path, monkeypatch):
    """Completed /practice: the same cap card plus the six-section summary
    and the dashboard link — no chooser, Start Practice, pool.js or the
    free-practice notice. The 30th answer's stale tabs are denied with the
    same page at 403."""
    from test_app import _answer_form, _csrf
    from free_tier import free_qids
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='cap-practice@example.com')
    with db.connect() as conn:
        qids = sorted(free_qids(conn, bank))
    for qid in qids[:29]:
        assert client.post('/practice/answer',
                           data=_answer_form(client, qid, 'A')).status_code == 200
    stale = _answer_form(client, qids[29], 'A', filt='2B')
    assert client.post('/practice/answer',
                       data=_answer_form(client, qids[29], 'B')).status_code == 200
    for path in ['/practice', '/practice/next?filter=1A', '/practice/next']:
        html = client.get(path).data.decode()
        # A real page heading: removing the chooser's h1 must not leave the
        # capped practice page without an h1.
        assert '<h1>Practice</h1>' in html, path
        for text in CAP_CARD_COPY:
            assert text in html, (path, text)
        assert 'href="/options#subscription"' in html
        # every practice-initiation affordance is gone
        assert 'Start Practice' not in html and 'pool-panel' not in html
        assert 'pool.js' not in html and 'name="qid"' not in html
        assert '<strong>Free practice</strong>' not in html
        # completed-sections summary + dashboard link
        assert 'Your free sample is complete' in html
        assert html.count('<li><span><strong>') == 6
        assert html.count('5 / 5 answered') == 6
        assert 'View your section overview' in html
        assert 'href="/app"' in html
        marker = html.index('id="cap-sample-progress"')
        assert '<progress' in html[max(0, marker - 30):marker]
    # Denial body for stale mutations is the same capped page.
    stale = dict(stale, csrf_token=_csrf(client))
    denied = client.post('/practice/answer', data=stale)
    assert denied.status_code == 403
    assert b'Free sample complete' in denied.data and b'name="qid"' not in denied.data


def test_completed_sample_denies_practice_initiation_and_mutations(tmp_path, monkeypatch):
    """Once the sample is fully answered (30 distinct answered sample QIDs),
    further free practice is denied server-side: direct GET with any filter,
    plus stale multi-tab signed answer/skip/display requests, with no
    question content and no writes. History and sessions stay intact."""
    from free_tier import free_qids, sample_progress
    from test_app import _answer_form
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='capped@example.com')
    with db.connect() as conn:
        qids = sorted(free_qids(conn, bank))
    for qid in qids[:28]:
        assert client.post('/practice/answer',
                           data=_answer_form(client, qid, 'A')).status_code == 200
    stale = _answer_form(client, qids[28], 'A', filt='2B')  # a tab loaded pre-completion
    stale_skip = dict(stale, choice='')
    assert client.post('/practice/answer',
                       data=_answer_form(client, qids[29], 'B')).status_code == 200
    assert client.post('/practice/answer',
                       data=_answer_form(client, qids[28], 'B')).status_code == 200
    with db.connect() as conn:
        assert sample_progress(conn, 1, bank)['complete']
    events_before = _count_rows('practice_events')
    views_before = _count_rows('question_views')
    for path, form in (('/practice/answer', stale), ('/practice/skip', stale_skip),
                       ('/practice/view', stale)):
        assert client.post(path, data=form).status_code == 403, path
    assert _count_rows('practice_events') == events_before
    assert _count_rows('question_views') == views_before
    # Direct GET filters serve no question content.
    for filt in ['all', 'Law', 'Ethics', *analytics.SECTIONS]:
        page = client.get('/practice/next', query_string={'filter': filt})
        assert page.status_code in (200, 302), filt
        if page.status_code == 200:
            html = page.data.decode()
            assert 'name="qid"' not in html and 'served_ref' not in html
            assert 'qcard' not in html and 'name="choice"' not in html
    # Missing CSRF still fails before cap logic runs; no bypass through it.
    bare = dict(stale, csrf_token='')
    assert client.post('/practice/answer', data=bare).status_code == 400
    assert client.post('/practice/skip', data=bare).status_code == 400
    with db.connect() as conn:
        assert sample_progress(conn, 1, bank)['complete']
    # Attempt history and the session survive every denial.
    assert _count_rows('practice_events') == events_before
    assert b'30 of 30 questions answered' in client.get('/app').data
    # A separate profile keeps unrestricted free practice.
    other = client.application.test_client()
    _signup(other, email='still-free@example.com')
    form = dict(re.findall(r'name="(csrf_token|qid|served_ref|filter|last)" value="([^"]*)"',
                           other.get('/practice/next').data.decode()))
    assert form['qid'] and other.post('/practice/answer',
                                      data=dict(form, choice='A', ajax='1')).status_code == 200
    assert _count_rows('practice_events') == events_before + 1


@pytest.mark.parametrize('source', ['payment', 'promo', 'admin'])
def test_paid_sources_bypass_cap_immediately_in_same_session(tmp_path, monkeypatch, source):
    """Full access from a purchase, promo redemption or admin-Active toggle
    lifts the cap on the very next request; the denied free request that
    precedes it preserved every saved answer."""
    import app
    import secrets
    from free_tier import free_qids
    from test_app import _answer_form, _csrf
    client, bank = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='cap-unlock@example.com')
    with db.connect() as conn:
        qids = sorted(free_qids(conn, bank))
    for qid in qids:
        assert client.post('/practice/answer',
                           data=_answer_form(client, qid, 'A')).status_code == 200
    # A stale completed-capable form (multi-tab) carries the still-valid
    # session CSRF taken from an auth page; /practice/next itself no longer
    # renders a question form once the sample is complete.
    stale = dict(_answer_form(client, qids[0], 'B'), csrf_token=_csrf(client))
    assert client.post('/practice/answer', data=stale).status_code == 403
    with db.connect() as conn:
        if source == 'payment':
            db.create_pending_purchase(conn, 1, 'fixture-checkout')
            db.mark_purchase_paid(conn, 'fixture-checkout')
            db.set_subscription_active(conn, 1, False)  # purchase is sufficient alone
        elif source == 'promo':
            code = secrets.token_hex(12)
            assert db.create_promo_code(conn, code, 1)[0] == 'ok'
            assert db.redeem_promo_code(conn, code, 1)[0] == 'ok'
        else:
            db.set_subscription_active(conn, 1, True)
        assert app._has_paid_access(conn, 1)
    # The same session continues as paid practice without relogin.
    assert client.get('/practice/next?filter=all').status_code == 200
    assert client.post('/practice/answer', data=stale).status_code == 200
    with db.connect() as conn:
        assert conn.execute(
            'SELECT COUNT(*) c FROM practice_events '
            'WHERE profile_id=1').fetchone()['c'] == 31


def test_deficient_bank_never_triggers_cap(tmp_path, monkeypatch):
    """A bank that cannot supply a full sample never completes and never
    caps: answering every available item keeps free practice usable."""
    import importer
    import question_quality
    from free_tier import free_qids, sample_progress
    client, base = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='short-cap@example.com')
    full = json.loads((Path(test_app.WEBAPP) / 'fixtures' /
                       'fixture-bank.json').read_text())
    with db.connect() as conn:
        one = sorted(free_qids(conn, base))[0]
        short = tmp_path / 'short.json'
        short.write_text(json.dumps(
            {**full, 'bank_version': 'CAP-SHORT',
             'items': [q for q in full['items'] if q['id'] == one]}))
        new_bank, _, _ = importer.import_bank(str(short), conn)
        question_quality.activate(conn, new_bank, base)
        assert not sample_progress(conn, 1, new_bank)['complete']
    page = client.get('/practice/next')
    assert page.status_code == 200 and b'name="qid"' in page.data
    dashboard = client.get('/app').data.decode()
    assert 'Only 1 of 30 sample questions are available' in dashboard
    assert '30 of 30 questions answered' not in dashboard
