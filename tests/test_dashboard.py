"""Dashboard metrics tests (dashboard_metrics.py + /app states).

Pins the contracts the owner cares about:
- every percentage carries its counts; insufficient-data for < MIN_SAMPLE;
- the readiness checklist is a binary 5-condition list, never a pass claim;
- degenerate mocks (< 10 answered or < 5 min) are excluded from aggregates;
- empty state renders for a brand-new account; loaded state for demo-like data;
- exam_date save/clear round-trips through Settings and drives the pace pill.
"""
import os
import re
import sys
import time

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import db as db_mod  # noqa: E402
import importer as importer_mod  # noqa: E402
import dashboard_metrics as dm  # noqa: E402
from test_app import _csrf, _mk_app, _signup, _signup_paid, _login  # noqa: E402


def _seed_practice(conn, profile_id, bh, n=20, acc=0.7, section="1A", seed=1):
    """Insert n practice events with the given accuracy, backdated so the
    recency check passes (all within the last day)."""
    import random
    rng = random.Random(seed)
    rows = conn.execute(
        "SELECT qid FROM question_bank WHERE bank_hash=? AND section=?",
        (bh, section)).fetchall()
    qids = [r["qid"] for r in rows]
    assert qids, "fixture bank must have questions in " + section
    now = time.time()
    for i in range(n):
        correct = rng.random() < acc
        conn.execute(
            "INSERT INTO practice_events (profile_id, bank_hash, qid, section,"
            " domain, topic, outcome, selected, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (profile_id, bh, qids[i % len(qids)], section,
             "Law" if section.startswith("1") else "Ethics",
             "topic-x", "correct" if correct else "incorrect",
             "A" if correct else "B", now - (n - i) * 60))
    conn.commit()


def _seed_mock(conn, profile_id, bh, score, answered=75, duration_s=4000,
               minutes_ago=1000):
    """Insert a completed attempt with a synthetic snapshot."""
    import json
    rows = conn.execute(
        "SELECT * FROM question_bank WHERE bank_hash=? LIMIT 75",
        (bh,)).fetchall()
    snapshot = [{
        "id": r["qid"], "stem": r["stem"],
        "options": json.loads(r["options_json"]), "correct": r["correct"],
        "rationale": r["rationale"], "source_reference": r["source_reference"],
        "domain": r["domain"], "section": r["section"], "task": r["task"],
        "topic": r["topic"],
    } for r in rows]
    started = time.time() - minutes_ago * 60
    cur = conn.execute(
        "INSERT INTO attempts (profile_id, mode, status, started_at, deadline,"
        " submitted_at, duration_s, score, answered, bank_hash, snapshot_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (profile_id, "mock", "completed", started, started + 5400,
         started + duration_s, duration_s, score, answered, bh,
         json.dumps({"questions": snapshot})))
    attempt_id = cur.lastrowid
    for i, q in enumerate(snapshot):
        sel = "A" if i < answered else None
        conn.execute(
            "INSERT INTO attempt_items (attempt_id, qid, position, selected,"
            " correct_flag) VALUES (?,?,?,?,?)",
            (attempt_id, q["id"], i + 1, sel,
             1 if (sel and i < score) else 0))
    conn.commit()
    return attempt_id


def _profile_id(conn, email):
    return conn.execute("SELECT id FROM profiles WHERE email=?",
                        (email,)).fetchone()[0]


# ------------------------------------------------------------- unit: metrics

def test_practice_summary_counts_and_recent(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"),
                             "U", "Ser")
    _seed_practice(conn, pid, bh, n=20, acc=0.7)
    s = dm.practice_summary(conn, pid, bh)
    assert s["answered"] == 20
    assert s["correct"] + s["incorrect"] == 20
    assert s["recent_answered"] == 20
    assert 0 <= s["recent_pct"] <= 100
    assert s["active_days"] >= 1
    assert len(s["sparkline"]) == 14
    assert set(s["by_section"].keys()) == set(dm.SECTIONS)
    conn.close()


def test_practice_summary_uses_one_snapshot(tmp_path, monkeypatch):
    _, bh = _mk_app(tmp_path, monkeypatch)
    path = str(tmp_path / 'app.sqlite3')
    reader, writer = db_mod.connect(path), db_mod.connect(path)
    try:
        pid = db_mod.create_user(writer, 'snapshot@example.com', None, 'QA', 'Fixture')
        _seed_practice(writer, pid, bh, n=1, acc=0)
        reads = []

        def interleave(sql):
            if 'practice_events' in sql:
                reads.append(1)
                if len(reads) == 2:
                    _seed_practice(writer, pid, bh, n=1, acc=1)

        reader.set_trace_callback(interleave)
        summary = dm.practice_summary(reader, pid, bh)
        assert summary['events'] == summary['recent_answered'] == 1
        assert summary['by_section']['1A']['answered'] == 1
        assert len(reads) == 1
    finally:
        reader.close()
        writer.close()


def test_practice_summary_none_when_empty(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    assert dm.practice_summary(conn, pid, bh) is None
    conn.close()


def test_coverage_union_practice_and_mocks(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    _seed_practice(conn, pid, bh, n=10)
    _seed_mock(conn, pid, bh, score=40)
    cov = dm.coverage(conn, pid, bh)
    assert cov["total"] == 75  # fixture bank
    assert cov["seen"] >= 10
    assert 0 < cov["pct"] <= 100
    conn.close()


def test_degenerate_mock_excluded_from_trend(tmp_path, monkeypatch):
    """A completed attempt with 2 answered in 29s must NOT poison aggregates."""
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    _seed_mock(conn, pid, bh, score=60, duration_s=5000)   # good
    _seed_mock(conn, pid, bh, score=1, answered=2, duration_s=29)  # degenerate
    m = dm.mock_summary(conn, pid, bh)
    assert m["completed"] == 1
    assert m["degenerate"] == 1
    assert len(m["trend"]) == 1
    assert m["trend"][0]["score"] == 60
    assert m["latest"]["pct"] == dm.pct(60, 75)
    conn.close()


def test_readiness_checklist_five_conditions(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    # 80% accuracy in 1A only (12 distinct qids of 75) + 2 mocks at 80%.
    # The mocks' 75-attempt_item qids are fixture-bank qids, so coverage ends
    # up high — pin the actual outcome instead of assuming < 80%.
    _seed_practice(conn, pid, bh, n=20, acc=0.8, section="1A")
    _seed_mock(conn, pid, bh, score=60)  # 80%
    _seed_mock(conn, pid, bh, score=60, minutes_ago=500)  # 80%
    p = dm.practice_summary(conn, pid, bh)
    cov = dm.coverage(conn, pid, bh)
    m = dm.mock_summary(conn, pid, bh)
    r = dm.readiness(conn, pid, bh, p, cov, m)
    assert r["total"] == 5
    by_key = {c_["key"]: c_ for c_ in r["checks"]}
    assert set(by_key) == {"recent_accuracy", "mocks", "coverage",
                           "sections", "recency"}
    assert by_key["recent_accuracy"]["ok"]       # 80% >= 70%
    assert by_key["mocks"]["ok"]                 # 2 of last 3 at target
    # 1A is the only measured section and it is above the floor
    assert by_key["sections"]["ok"]
    assert "1 of 6 sections" in by_key["sections"]["evidence"]
    assert by_key["recency"]["ok"]               # seeded within the last day
    # coverage: mocks saw 75 fixture qids -> high; assert consistency not guess
    assert by_key["coverage"]["ok"] == (cov["pct"] >= 80)
    conn.close()


def test_readiness_coverage_fails_when_low(tmp_path, monkeypatch):
    """Practice in one small slice of the bank only -> coverage check fails."""
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    _seed_practice(conn, pid, bh, n=10, acc=0.8, section="1A")  # 12 of 75 qids
    p = dm.practice_summary(conn, pid, bh)
    cov = dm.coverage(conn, pid, bh)
    m = dm.mock_summary(conn, pid, bh)
    r = dm.readiness(conn, pid, bh, p, cov, m)
    by_key = {c_["key"]: c_ for c_ in r["checks"]}
    assert not by_key["coverage"]["ok"]
    assert "of 75 questions seen" in by_key["coverage"]["evidence"]
    assert not by_key["mocks"]["ok"]
    conn.close()


def test_readiness_all_green(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    # cover >= 80% of the bank across all six sections with 80% accuracy
    for s in dm.SECTIONS:
        _seed_practice(conn, pid, bh, n=8, acc=0.8, section=s)
    _seed_mock(conn, pid, bh, score=60)
    _seed_mock(conn, pid, bh, score=60, minutes_ago=500)
    d = dm.dashboard(conn, pid, bh)
    assert d["readiness"]["passed"] == 5
    assert d["readiness"]["ready"] is True
    conn.close()


def test_dashboard_batches_sections_and_keeps_distinct_history(tmp_path, monkeypatch):
    _, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / 'app.sqlite3'))
    try:
        pid = db_mod.create_user(conn, 'batch@example.com', None, 'QA', 'Fixture')
        other = db_mod.create_user(conn, 'other@example.com', None, 'QA', 'Fixture')
        _seed_practice(conn, pid, bh, n=1, acc=1)
        _seed_practice(conn, pid, bh, n=2, acc=0)
        _seed_practice(conn, other, bh, n=3, acc=1)
        _seed_mock(conn, pid, bh, score=0, answered=0)
        reads = []
        conn.set_trace_callback(lambda sql: reads.append(1))
        dash = dm.dashboard(conn, pid, bh)
        assert dash['coverage']['seen'] == 75
        assert all(s['seen'] == s['bank'] for s in dash['coverage']['per_section'].values())
        assert dash['backlog']['total'] == dash['backlog']['per_section']['1A'] == 1
        assert len(reads) <= 6
    finally:
        conn.close()


def test_review_backlog_counts(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    _seed_practice(conn, pid, bh, n=10, acc=0.0, section="1A")  # never correct
    bl = dm.review_backlog(conn, pid, bh)
    assert bl["total"] >= 1
    assert bl["per_section"]["1A"] >= 1
    conn.close()


def test_pace_requires_exam_date(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    _seed_practice(conn, pid, bh, n=10)
    p = dm.practice_summary(conn, pid, bh)
    m = dm.mock_summary(conn, pid, bh)
    assert dm.pace_against_date(p, m, None) is None
    future = time.time() + 20 * 86400
    pace = dm.pace_against_date(p, m, future)
    assert pace["days_left"] in (19, 20)
    conn.close()


# ------------------------------------------------------------- unit: app states

def test_dashboard_empty_state_for_new_user(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    assert _signup_paid(c, email="new@example.com").status_code in (302, 303)
    page = c.get("/app")
    html = page.data.decode()
    assert page.status_code == 200
    assert "Welcome to ClickCert" in html          # empty state
    assert "Exam readiness" not in html            # no checklist yet
    assert "mode-grid" not in html                 # owner: no nav tiles on dashboard


def test_dashboard_loaded_state_with_data(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    db_mod.set_subscription_active(conn, pid, True)
    _seed_practice(conn, pid, bh, n=20, acc=0.75)
    _seed_mock(conn, pid, bh, score=55)
    conn.close()
    assert _login(c, "u@example.com").status_code in (302, 303)
    page = c.get("/app")
    html = page.data.decode()
    assert page.status_code == 200
    assert "Welcome to ClickCert" not in html
    assert "Exam readiness" in html
    assert "readiness-list" in html
    # Bank coverage stat TILE removed (owner): it duplicated the readiness
    # checklist's coverage condition, which keeps the "Bank coverage" label.
    assert '>Bank coverage</span>\n    <span class="dstat-bar">' not in html
    assert "dstat-bar" not in html
    # exactly 4 stat tiles in the row (accuracy, streak, latest mock, time studied)
    assert len(re.findall(r'class="dstat(?: dstat-empty)?"', html)) == 4
    assert "Section mastery" in html
    assert "Mock exam trend" in html
    assert "Practice · last 14 days" in html
    # not a pass prediction — the disclaimer must be present
    assert "not a pass prediction" in html
    # checklist renders 5 conditions
    assert html.count('class="rcheck ') == 5


@pytest.mark.parametrize('answered', [2, 5])
def test_section_mastery_labels_correct_over_answered(tmp_path, monkeypatch, answered):
    client, bank = _mk_app(tmp_path, monkeypatch)
    assert _signup_paid(client, email='mastery-label@example.com').status_code in (302, 303)
    with db_mod.connect(str(tmp_path / 'app.sqlite3')) as conn:
        pid = _profile_id(conn, 'mastery-label@example.com')
        _seed_practice(conn, pid, bank, n=answered, acc=0.4)
        row = conn.execute('SELECT qid, domain, topic FROM question_bank WHERE bank_hash=? AND section=? LIMIT 1',
                           (bank, '1A')).fetchone()
        conn.execute('INSERT INTO practice_events (profile_id,bank_hash,qid,section,domain,topic,outcome,selected,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                     (pid, bank, row['qid'], '1A', row['domain'], row['topic'], 'skipped', None, time.time()))
        conn.commit()
        summary = dm.practice_summary(conn, pid, bank)
        assert summary is not None
        section = summary['by_section']['1A']
    response = client.get('/app')
    assert response.status_code == 200
    labels = re.findall(r'<span class="mastery-meta">(.*?)</span>', response.text)
    assert len(labels) == 6
    assert labels[0] == f"{section['correct']}/{answered} correct · 1 skipped"
    assert all(' answered' not in label and ' correct' in label for label in labels)
    mastery = response.text.split('id="mastery-title"', 1)[1]
    assert ('insufficient data' in mastery.split('class="mastery-meta"', 1)[0]) == (answered < dm.MIN_SAMPLE)


def test_dashboard_partial_state_practice_only(tmp_path, monkeypatch):
    """Practiced but never mocked: mock widgets prompt, not zero."""
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    db_mod.set_subscription_active(conn, pid, True)
    _seed_practice(conn, pid, bh, n=12, acc=0.7)
    conn.close()
    assert _login(c, "u@example.com").status_code in (302, 303)
    html = c.get("/app").data.decode()
    assert "No mock exams yet" in html
    assert "Start a mock exam" in html
    assert "Exam readiness" in html  # checklist still renders


def test_dashboard_degenerate_mock_not_in_trend(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    db_mod.set_subscription_active(conn, pid, True)
    _seed_mock(conn, pid, bh, score=60)
    _seed_mock(conn, pid, bh, score=1, answered=2, duration_s=29)
    conn.close()
    assert _login(c, "u@example.com").status_code in (302, 303)
    html = c.get("/app").data.decode()
    assert "80.0%" in html                       # the good mock
    assert "1 early submit(s) excluded" in html  # degenerate labelled


def test_options_exam_date_roundtrip(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    assert _signup(c, email="d@example.com").status_code in (302, 303)
    # give the account some data so the dashboard renders the loaded state
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    db_mod.set_subscription_active(conn, pid, True)
    _seed_practice(conn, pid, bh, n=12, acc=0.7)
    conn.close()
    assert _login(c, "u@example.com").status_code in (302, 303)
    page = c.get("/options")
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.data.decode()).group(1)
    # invalid date rejected
    bad = c.post("/options", data={
        "csrf_token": token, "action": "prefs", "default_filter": "all",
        "exam_date": "not-a-date"})
    assert bad.status_code == 400
    assert "valid date" in bad.data.decode()
    # valid date saves
    page = c.get("/options")
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.data.decode()).group(1)
    ok = c.post("/options", data={
        "csrf_token": token, "action": "prefs", "default_filter": "all",
        "exam_date": "2027-01-15"})
    assert ok.status_code == 200
    html = c.get("/options").data.decode()
    assert 'value="2027-01-15"' in html
    # dashboard shows the pace pill
    dash = c.get("/app").data.decode()
    assert "Exam 2027-01-15" in dash
    assert "days left" in dash
    # clear it
    page = c.get("/options")
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.data.decode()).group(1)
    c.post("/options", data={
        "csrf_token": token, "action": "prefs", "default_filter": "all",
        "exam_date": ""})
    dash = c.get("/app").data.decode()
    assert "Set your exam date" in dash


def test_exam_date_migration_on_old_db(tmp_path, monkeypatch):
    """A pre-exam_date prefs table gains the column via migration."""
    import sqlite3
    dbfile = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(str(dbfile))
    conn.executescript(
        "CREATE TABLE prefs (profile_id INTEGER PRIMARY KEY,"
        " default_filter TEXT NOT NULL DEFAULT 'all',"
        " rationale_collapsed INTEGER NOT NULL DEFAULT 1);"
        "INSERT INTO prefs (profile_id) VALUES (1);")
    conn.commit()
    conn.close()
    conn = db_mod.connect(str(dbfile))
    db_mod.add_exam_date_column(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(prefs)")}
    assert "exam_date" in cols
    # idempotent
    db_mod.add_exam_date_column(conn)
    conn.close()


def test_dashboard_missing_prefs_row_is_healed(tmp_path, monkeypatch):
    """Legacy profile whose prefs row is missing: dashboard must not
    KeyError/None-crash; it renders and the row is healed lazily."""
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    from werkzeug.security import generate_password_hash
    pid = db_mod.create_user(conn, "u@example.com",
                             generate_password_hash("Password1"), "U", "Ser")
    db_mod.set_subscription_active(conn, pid, True)
    conn.execute("DELETE FROM prefs WHERE profile_id=?", (pid,))
    conn.commit()
    _seed_practice(conn, pid, bh, n=10, acc=0.7)
    conn.close()
    assert _login(c, "u@example.com").status_code in (302, 303)
    # first /app hit heals the row (render has no data yet on THAT request's
    # view — the heal happens before the read, so the metric reads do see it)
    page = c.get("/app")
    html = page.data.decode()
    assert page.status_code == 200
    assert "Exam readiness" in html
    # healed: the row now exists
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert conn.execute("SELECT 1 FROM prefs WHERE profile_id=?",
                        (pid,)).fetchone() is not None
    conn.close()
    # and the exam-date save now works on the healed row
    page = c.get("/options")
    tok = re.search(r'name="csrf_token" value="([^"]+)"',
                    page.data.decode()).group(1)
    r = c.post("/options", data={"csrf_token": tok, "action": "prefs",
                                 "default_filter": "all",
                                 "exam_date": "2027-03-01"})
    assert r.status_code == 200
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute("SELECT exam_date FROM prefs WHERE profile_id=?",
                       (pid,)).fetchone()
    assert row and row["exam_date"] is not None
    html = c.get("/app").data.decode()
    assert "Exam 2027-03-01" in html
    conn.close()
