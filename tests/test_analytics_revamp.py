"""Analytics gates and learner-facing evidence, using disposable fixture data."""
import dashboard_metrics as dm
from test_app import _mk_app, _signup_paid as _signup
import db
import pytest
from test_dashboard import _seed_practice, _seed_mock


@pytest.mark.parametrize('completed,recent,missing,seen,total,expected', [
    (0, 0, True, 0, 75, 'first_mock'),
    (1, 4, True, 50, 75, 'recent_accuracy_reliable'),
    (1, 5, True, 50, 75, 'practice_min_per_section'),
    (1, 30, False, 50, 75, 'mock_vs_previous'),
    (2, 30, False, 49, 75, 'coverage_sample'),
    (2, 30, False, 50, 75, None),
    (2, 30, False, 3, 3, None),
    (2, 30, False, 0, 0, 'coverage_sample'),
])
def test_gate_priorities_and_small_banks(completed, recent, missing, seen, total, expected):
    sections = {s: {'answered': dm.MIN_SAMPLE} for s in dm.SECTIONS}
    if missing:
        sections.pop('2C')
    practice = {'by_section': sections, 'recent_answered': recent, 'answered': 30}
    progress = dm.analytics_progress(None, 1, 'fixture', practice, {'completed': completed},
                                     cov={'seen': seen, 'total': total})
    assert progress['full'] == (expected is None)
    assert (progress['next_action']['key'] if progress['next_action'] else None) == expected
    assert len(progress['gates']) == 5
    if progress['next_action']:
        assert progress['next_action']['href'].startswith(('/mock', '/practice'))
    if missing:
        assert progress['gates'][0]['have'] == 0
        assert progress['gates'][0]['sections'][0]['key'] == '2C'


def test_empty_page_has_single_action_and_no_pace(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/analytics').data.decode()
    assert 'analytics-page' in html
    assert 'Your analytics are taking shape' in html
    assert html.count('class="analytics-gate ') == 5
    assert html.count('class="btn primary analytics-action"') == 1
    assert 'No practice activity recorded yet' in html
    assert 'Coverage counts distinct bank questions encountered in practice or allocated to a mock exam, including unviewed or unanswered mock exam items. It does not confirm every question was viewed.' in html
    assert 'Your pace' not in html
    assert '0/0' not in html


def test_mock_explanation_separates_skips_and_real_topic_misses():
    questions = [dict(id=str(i), domain='Law', section='1A', topic='Consent') for i in range(12)]
    items = [dict(qid=str(i), selected='B' if i < 7 else None, correct_flag=i < 5) for i in range(12)]
    detail = dm.analytics_mock_explanation({'questions': questions}, items)
    assert detail['by_domain']['Law']['skipped'] == 5
    assert detail['by_section']['1A']['attempted'] == 7
    assert detail['by_section']['1A']['quota'] == 12
    assert len(detail['by_section']) == 1
    assert detail['miss_total'] == 2
    assert detail['misses'][0]['topic'] == 'Consent'
    assert detail['misses'][0]['count'] == 2
    questions[6]['topic'] = 'Privilege'
    detail = dm.analytics_mock_explanation({'questions': questions}, items)
    assert detail['misses'][0]['topic'] is None


def test_analytics_streams_only_breakdown_fields(tmp_path, monkeypatch):
    import analytics
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    try:
        _seed_practice(conn, 1, bh, n=6, acc=1)
    finally:
        conn.close()
    original = analytics.practice_breakdown
    observed = []

    def check_stream(events):
        streaming = iter(events) is events
        assert streaming

        def inspect_rows():
            for row in events:
                observed.append(set(row.keys()))
                yield row
        return original(inspect_rows())

    monkeypatch.setattr(analytics, 'practice_breakdown', check_stream)
    assert client.get('/analytics').status_code == 200
    assert observed == [{'outcome', 'section', 'domain', 'topic'}] * 6


def test_practice_evidence_orders_strengths_topics_and_counted_readiness(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    _seed_practice(conn, 1, bh, n=6, acc=0, section='1A')
    _seed_practice(conn, 1, bh, n=6, acc=1, section='2A')
    dash = dm.dashboard(conn, 1, bh)
    from analytics import practice_breakdown
    events = [dict(r) for r in conn.execute('SELECT * FROM practice_events')]
    view = dm.analytics_practice_evidence(dash, practice_breakdown(events))
    assert view['strengths'][0]['key'] == '2A'
    assert view['opportunities'][0]['key'] == '1A'
    assert not view.get('topics')
    assert len(view['missing']) == 4
    weak = next(c for c in view['checks'] if c['key'] == 'sections')
    assert '0/6 correct (0.0%)' in weak['evidence']
    dash['coverage'].update(total=0, seen=0, pct=0)
    view = dm.analytics_practice_evidence(dash, practice_breakdown(events))
    assert '0/0' not in next(c for c in view['checks'] if c['key'] == 'coverage')['evidence']
    conn.close()


@pytest.mark.parametrize('minimum,seen', [(5, 0), (5, 4), (5, 5), (7, 6), (7, 7)])
def test_coverage_explains_minimum_once_without_repeated_sample_sizes(tmp_path, monkeypatch, minimum, seen):
    monkeypatch.setattr(dm, 'MIN_SAMPLE', minimum)
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    with db.connect(str(tmp_path / 'app.sqlite3')) as conn:
        _seed_practice(conn, 1, bh, n=seen, acc=1, section='1A')
        coverage = dm.coverage(conn, 1, bh)
    html = client.get('/analytics').data.decode()
    bank_coverage = html.split('<h3>Bank coverage</h3>', 1)[1].split('<h3>Practice review backlog</h3>', 1)[0]
    descriptor = f'Coverage percentages appear after at least {minimum} questions are seen overall or within a section.'
    assert bank_coverage.count(descriptor) == 1
    assert f'<small>{descriptor}</small>' in bank_coverage
    assert '(n=' not in bank_coverage
    assert f'{seen}/{coverage["total"]} questions seen' in bank_coverage
    assert f'{seen}/{coverage["per_section"]["1A"]["bank"]} seen' in bank_coverage
    if seen < minimum:
        assert 'insufficient data' in bank_coverage
        assert '%' not in bank_coverage
    else:
        assert f'({coverage["pct"]}%)' in bank_coverage
        assert f'({coverage["per_section"]["1A"]["pct"]}%)' in bank_coverage
    # Other analytics sections retain their existing sample-size labels.
    assert 'insufficient data (n=0)' in html


def test_coverage_rows_show_code_and_section_name(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    _seed_practice(conn, 1, bh, n=6, acc=1, section='1A')
    conn.commit()
    conn.close()
    html = client.get('/analytics').data.decode()
    assert '1A. Consent, Confidentiality, and Privilege' in html
    assert '1B. Limits to Confidentiality and Mandated Reporting' in html
    assert '2C. Practice Policies and Professional Responsibilities' in html
    assert 'Topic misses' not in html


@pytest.mark.parametrize('state', ['thin', 'mid', 'practice-only', 'active'])
def test_page_evidence_and_qualifying_mock_states(tmp_path, monkeypatch, state):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    if state == 'thin':
        _seed_practice(conn, 1, bh, n=4, acc=1)
    elif state == 'mid':
        for section in ['1A', '2A']:
            _seed_practice(conn, 1, bh, n=7, acc=0, section=section)
    else:
        for section in dm.SECTIONS:
            _seed_practice(conn, 1, bh, n=10, acc=0.8, section=section)
    if state == 'active':
        for score, minutes in [(40, 1600), (50, 1000), (55, 500)]:
            latest_id = _seed_mock(conn, 1, bh, score=score, answered=70, minutes_ago=minutes)
        _seed_mock(conn, 1, bh, score=1, answered=2, duration_s=29, minutes_ago=1)
    conn.execute('UPDATE prefs SET exam_date=? WHERE profile_id=1', (2000000000,))
    conn.commit()
    conn.close()
    response = client.get('/analytics')
    assert response.status_code == 200
    html = response.data.decode()
    assert 'Why you scored the way you did' in html
    assert 'Where you’re strong and where to focus' in html
    assert 'Readiness study checks' in html
    assert 'Backlog-specific filter is unavailable' in html
    if state == 'thin':
        assert 'insufficient data (n=4)' in html
        assert '100.0%' not in html
    if state == 'active':
        assert 'Your analytics are taking shape' not in html
        assert 'Your pace' in html and '<svg' in html
        assert '55/75 (73.3%)' in html
        assert '1 early submit(s) excluded' in html
        assert f'Mock exam {latest_id}' in html
        assert f'Last {dm.ANALYTICS_TREND_SENTENCE_MOCKS} qualifying mock exams' in html
        assert '6.7 percentage points' in html
        assert '<details><summary>View mock exam scores as a table</summary>' in html
    else:
        assert html.count('class="btn primary analytics-action"') == 1
        assert 'Your pace' not in html
        assert f'Last {dm.ANALYTICS_TREND_SENTENCE_MOCKS} qualifying mock exams' not in html


def test_revamp_has_scoped_responsive_styles_and_version(tmp_path, monkeypatch):
    import app
    from pathlib import Path
    assert app.APP_VERSION == 'v1.9.1'
    css = (Path(__file__).resolve().parents[1] / 'static/style.css').read_text()
    assert '.analytics-page .analytics-banner' in css
    assert '.analytics-page .analytics-chart-date' in css
    assert '.analytics-page .analytics-stats' in css
    assert '.analytics-page .analytics-notes h2' in css
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    assert 'style.css?v=30' in client.get('/analytics').data.decode()


def test_empty_bank_does_not_render_zero_denominators(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    # Present an empty active bank via the established route helper, not bank edits.
    import app
    monkeypatch.setattr(app, 'bank_ready', lambda conn: (None, []))
    html = client.get('/analytics').data.decode()
    assert '0/0' not in html
    assert 'No question bank imported yet' in html


def test_mock_allocation_comes_from_snapshot_even_when_item_missing():
    snapshot = {'questions': [dict(id='one', section='1A', domain='Law', topic='Consent')]}
    detail = dm.analytics_mock_explanation(snapshot, [])
    assert detail['by_domain']['Law']['allocated'] == 1
    assert detail['by_domain']['Law']['skipped'] == 1
    assert detail['by_section']['1A']['allocated'] == 1
    assert not detail['misses']


def test_mock_page_suppresses_thin_bucket_percentages_and_counts_skips(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    _seed_mock(conn, 1, bh, score=10, answered=13)
    conn.close()
    html = client.get('/analytics').data.decode()
    assert '10/75 (13.3%)' in html  # total score keeps full denominator
    assert 'insufficient data (n=1)' in html
    assert 'insufficient data (n=0)' in html
    assert '1/12 answered versus section quota' in html
    assert '<td>11</td>' in html  # unselected allocation, not a miss
    assert '0/1</td><td><span class="muted">insufficient data (n=1)' in html
    assert 'First qualifying mock exam — no prior score to compare.' in html
    assert f'Last {dm.ANALYTICS_TREND_SENTENCE_MOCKS} qualifying mock exams' not in html
    assert 'Your pace' not in html


def test_ready_verdict_only_when_existing_checks_are_all_true(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    for section in dm.SECTIONS:
        _seed_practice(conn, 1, bh, n=8, acc=1, section=section)
    _seed_mock(conn, 1, bh, score=60)
    assert 'You’re ready — sit a final mock to confirm.' not in client.get('/analytics').data.decode()
    _seed_mock(conn, 1, bh, score=60, minutes_ago=500)
    assert 'You’re ready — sit a final mock to confirm.' in client.get('/analytics').data.decode()
    conn.close()


def test_progress_empty_has_five_numeric_gates_and_one_priority_action(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    progress = dm.analytics_progress(conn, 1, bh, None, {'completed': 0})
    assert not progress['full']
    assert [g['key'] for g in progress['gates']] == [
        'practice_min_per_section', 'recent_accuracy_reliable', 'first_mock',
        'mock_vs_previous', 'coverage_sample']
    assert all(not g['met'] and g['remaining'] == g['need'] for g in progress['gates'])
    assert progress['next_action']['key'] == 'first_mock'
    assert progress['next_action']['endpoint'] == 'mock_home'
    assert dm.dashboard(conn, 1, bh)['progress'] == progress
    conn.close()


def test_analytics_sections_metrics_and_empty_copy_are_accessible(tmp_path, monkeypatch):
    import re
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    html = client.get('/analytics').data.decode()
    assert 'No completed mock yet — your practice picture is below. Your score breakdown unlocks after your first completed mock exam.' in html
    for attrs, body in re.findall(r'<section\b([^>]*)>(.*?)</section>', html, re.S):
        label = re.search(r'aria-labelledby="([^"]+)"', attrs)
        assert label, attrs
        assert re.search(r'<h[23][^>]*id="' + label[1] + '"', body)
    assert '<h2 id="analytics-notes-title">About these statistics</h2>' in html
    assert html.count('class="dstat"') == 3
    assert html.count('class="dstat-label"') == 3
    assert 'Recent practice' in html and 'Latest mock' in html and 'Best mock' in html
    assert html.count('class="btn primary analytics-action"') == 1
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    for section in dm.SECTIONS:
        _seed_practice(conn, 1, bh, n=8, acc=1, section=section)
    _seed_mock(conn, 1, bh, score=60)
    _seed_mock(conn, 1, bh, score=60, minutes_ago=500)
    html = client.get('/analytics').data.decode()
    assert '<h3 id="readiness-title" class="analytics-ready">You’re ready — sit a final mock to confirm.</h3>' in html
    assert 'Unchanged (0.0 percentage points)' in html
    assert html.count('class="dstat-of"') == 3
    assert 'No completed mock yet' not in html
    conn.close()


def test_analytics_evidence_invites_samples_without_changing_readiness(tmp_path, monkeypatch):
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    _seed_practice(conn, 1, bh, n=4, acc=1)
    dash = dm.dashboard(conn, 1, bh)
    from analytics import practice_breakdown
    stats = practice_breakdown([dict(r) for r in conn.execute('SELECT * FROM practice_events')])
    original = [dict(c) for c in dash['readiness']['checks']]
    view = dm.analytics_practice_evidence(dash, stats)
    checks = {c['key']: c for c in view['checks']}
    assert checks['sections']['label'] == 'Section practice samples'
    assert 'Only' not in checks['recent_accuracy']['evidence']
    assert '4 answered so far' in checks['recent_accuracy']['evidence']
    assert '1 more' in checks['recent_accuracy']['evidence']
    assert dash['readiness']['checks'] == original
    assert [c['ok'] for c in view['checks']] == [c['ok'] for c in original]
    conn.close()


@pytest.mark.parametrize('scores,expected', [([40, 45], 'Up 6.7 percentage points'),
    ([45, 40], 'Down 6.7 percentage points'), ([45, 45], 'Unchanged (0.0 percentage points)')])
def test_mock_comparison_is_precomputed_plain_english(scores, expected):
    helper = getattr(dm, 'analytics_mock_metrics', None)
    assert callable(helper)
    mocks = dict(best=max(scores), trend=[dict(score=s) for s in scores])
    result = helper(mocks)
    assert result['comparison'] == expected
    assert result['best_pct'] == dm.pct(max(scores), dm.MOCK_TOTAL)
    assert result['trend_comparison'] is None
    assert helper(dict(best=None, trend=[])) == dict(best_pct=None, comparison=None, trend_comparison=None)
    mocks['trend'].append(dict(score=50))
    assert helper(mocks)['trend_comparison'].startswith('Up ')


def test_actionable_gate_labels_follow_named_thresholds(monkeypatch):
    assert getattr(dm, 'ANALYTICS_MIN_PRACTICE_PER_SECTION', None) == dm.MIN_SAMPLE
    assert getattr(dm, 'ANALYTICS_RECENT_MIN_ANSWERED', None) == dm.MIN_SAMPLE
    monkeypatch.setattr(dm, 'ANALYTICS_MIN_PRACTICE_PER_SECTION', 7)
    monkeypatch.setattr(dm, 'ANALYTICS_RECENT_MIN_ANSWERED', 8)
    monkeypatch.setattr(dm, 'MOCK_MINUTES', 95)
    practice = dict(by_section={'1A': {'answered': 7}}, recent_answered=4, answered=7)
    progress = dm.analytics_progress(None, 1, '', practice, {'completed': 0}, cov={'seen': 0, 'total': 3})
    gates = progress['gates_by_key']
    assert gates['practice_min_per_section']['label'] == 'Answer 7 questions in each section (1 of 6 sections sampled)'
    assert gates['practice_min_per_section']['need'] == 7
    assert gates['recent_accuracy_reliable']['label'] == 'Answer 8 practice questions so your recent accuracy is reliable'
    assert gates['recent_accuracy_reliable']['remaining'] == 4
    assert gates['first_mock']['label'] == 'Complete your first full mock exam (75 questions, ~95 min)'
    assert gates['mock_vs_previous']['label'] == 'Complete a second mock exam so we can show movement vs the previous one'
    assert gates['coverage_sample']['label'] == 'See at least the first 3 questions in the bank'


@pytest.mark.parametrize('legacy', [False, True])
def test_latest_mock_inputs_are_profile_scoped_and_normalize_legacy(tmp_path, monkeypatch, legacy):
    import analytics
    import json
    client, bh = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    aid = _seed_mock(conn, 1, bh, score=10, answered=13)
    row = conn.execute('SELECT snapshot_json FROM attempts WHERE id=?', (aid,)).fetchone()
    snapshot = json.loads(row['snapshot_json'])
    if legacy:
        conn.execute('UPDATE attempts SET snapshot_json=? WHERE id=?', (json.dumps(snapshot['questions']), aid))
        conn.commit()
    helper = getattr(analytics, 'latest_mock_breakdown', None)
    assert callable(helper), 'immutable mock retrieval belongs in analytics, not the route'
    inputs = helper(conn, 1, aid)
    assert inputs['snapshot'] == snapshot
    assert len(inputs['items']) == dm.MOCK_TOTAL
    assert dm.analytics_mock_explanation(**inputs)['miss_total'] == 3
    assert helper(conn, 999, aid) is None
    assert helper(conn, 1, aid + 1000) is None
    conn.close()


@pytest.mark.parametrize('exam_date', [None, 2000000000])
def test_saved_exam_date_is_profile_scoped_and_read_only(tmp_path, monkeypatch, exam_date):
    import analytics
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client)
    conn = db.connect(str(tmp_path / 'app.sqlite3'))
    conn.execute('UPDATE prefs SET exam_date=? WHERE profile_id=?', (exam_date, 1))
    conn.commit()
    helper = getattr(analytics, 'saved_exam_date', None)
    assert callable(helper), 'saved exam-date retrieval belongs in analytics, not db or the route'
    changes = conn.total_changes
    assert helper(conn, 1) == exam_date
    assert helper(conn, 999) is None
    assert conn.total_changes == changes
    conn.close()
