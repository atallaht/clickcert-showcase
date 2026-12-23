"""CC-006 (issue #22): real two-connection races on the attempt lifecycle.

Every acceptance probe here drives a genuinely concurrent second SQLite
connection (a second worker) against a request running in another thread
on the app's test client. The race window is pinned deterministically: the
harness pauses the app request at its attempt-status read, runs the
competing terminal transition on a raw second connection, and releases the
request — no sleep guessing decides the outcome. Assertions accept either
serialization of the two workers but must hold under both: completed or
abandoned attempts cannot be mutated, competing transitions cannot
resurrect terminal attempts, and graded aggregates
(score/answered/correct flags) always agree with the saved items and the
frozen snapshot.

Note: probes suspend the request INSIDE the race via a wrapper around
db.connect; only statements matching the probe's exact pause SQL pause, and
the harness records whether the competing transition could complete while
the request was suspended (it serialized first — the legacy interleaving)
or had to wait at the single write lock (the request's check+write
transaction serialized first). The test branches on the measured
serialization, then asserts the lifecycle invariant for that branch.
"""
import contextlib
import json
import os
import sys
import threading
import time

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)
# Unique scratch DB/secret established BEFORE any app/db import (docs/qa.md
# isolation rules; never the canonical DB, per-run isolation stays with the
# tmp_path fixtures below).
os.environ.setdefault(
    "LCSW_DB_PATH",
    os.path.join(WEBAPP, "data",
                 f"test-attempt-lifecycle-{os.getpid()}.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "attempt-lifecycle-cc22-secret")

import db as db_mod  # noqa: E402
import app as app_mod  # noqa: E402
from test_app import _csrf, _mk_app, _signup_paid as _signup  # noqa: E402


# The exact status read the routes/service use for transition decisions, and
# the profile request-time sweep's candidate read.
_ROUTE_ATTEMPT_READ = "SELECT * FROM attempts WHERE id=? AND profile_id=?"
_SWEEP_READ = ("SELECT * FROM attempts WHERE profile_id = ? AND status = "
               "'in_progress' AND deadline < ?")


class _PausedConnection:
    """Read-only-invisible proxy around one SQLite connection whose
    execute() pauses on the probe SQL. sqlite3.Connection does not allow
    attribute replacement, so every access is delegated."""

    def __init__(self, conn, harness):
        self._conn = conn
        self._harness = harness

    def execute(self, sql, *args):
        cursor = self._conn.execute(sql, *args)
        matched = self._harness.pause_sql in " ".join(str(sql).split())
        if matched:
            # Pause only after the read returned its row: the legacy code
            # decides on that row and then writes, with no transaction in
            # between — exactly the interleaving window under test.
            self._harness.entered.set()
            if not self._harness.release.wait(15.0):
                raise RuntimeError("race harness pause timed out")
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)


class _SecondWorkerRace:
    """Deterministic two-connection race (CC-006 probes).

    Patch db.connect while the race window is open so the app request's
    status read pauses. The main thread then runs a competing lifecycle
    transition on a fresh raw connection — a genuine second worker — and
    releases the request thread. `serialized_first` in competing_transition()
    reports whether the transition could complete while the request was
    suspended (True for the request → legacy check-then-write gap; the
    transition won) or had to wait at the single write lock (the request's
    transaction serialized first)."""

    def __init__(self, pause_sql):
        self.pause_sql = " ".join(pause_sql.split())
        self.entered = threading.Event()
        self.release = threading.Event()
        self._restore_db = None
        self._restore_app = None

    def __enter__(self):
        self._restore_db = db_mod.connect
        self._restore_app = app_mod.connect

        def patched_connect(*args, **kwargs):
            return _PausedConnection(self._restore_db(*args, **kwargs), self)

        db_mod.connect = patched_connect
        app_mod.connect = patched_connect  # get_db binds connect by name
        return self

    def __exit__(self, *exc):
        db_mod.connect = self._restore_db
        app_mod.connect = self._restore_app
        return False

    def competing_transition(self, transition, wait_for_block=1.0):
        assert self.entered.wait(10.0), "request never reached the paused read"
        out = {}

        def run():
            conn = db_mod.connect()
            try:
                out["result"] = transition(conn)
            except BaseException as exc:  # surfaced below, not swallowed
                out["error"] = exc
            finally:
                conn.close()

        worker = threading.Thread(target=run)
        worker.start()
        worker.join(wait_for_block)
        serialized_first = worker.is_alive()
        self.release.set()
        worker.join(45.0)
        if "error" in out:
            raise out["error"]
        return out.get("result"), serialized_first


def _run_request(fn):
    """Run one test-client request on its own thread; join with timeout,
    never swallow request errors."""
    out = {}

    def run():
        try:
            out["result"] = fn()
        except BaseException as exc:
            out["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(45.0)
    assert not worker.is_alive(), "request thread hung"
    if "error" in out:
        raise out["error"]
    return out["result"]


# ------------------------------------------------------------- state helpers

def _start_mock(c):
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    with db_mod.connect() as conn:
        row = conn.execute("SELECT * FROM attempts WHERE status='in_progress'"
                           " ORDER BY id DESC").fetchone()
        return dict(row)


def _answer(c, attempt_id, qid, choice, pos):
    return c.post(f"/mock/{attempt_id}/answer",
                  data={"csrf_token": _csrf(c), "qid": qid,
                        "choice": choice, "position": str(pos)})


def _flag(c, attempt_id, qid, flagged="1"):
    return c.post(f"/mock/{attempt_id}/flag",
                  data={"csrf_token": _csrf(c), "qid": qid,
                        "flagged": flagged})


def _snapshot(conn, attempt_id):
    row = conn.execute("SELECT snapshot_json FROM attempts WHERE id=?",
                       (attempt_id,)).fetchone()
    return {q["id"]: q for q in json.loads(row["snapshot_json"])["questions"]}


def _attempt(conn, attempt_id):
    row = conn.execute("SELECT * FROM attempts WHERE id=?",
                       (attempt_id,)).fetchone()
    return dict(row) if row else None


def _items(conn, attempt_id):
    return {r["qid"]: dict(r) for r in conn.execute(
        "SELECT qid, position, selected, correct_flag FROM attempt_items"
        " WHERE attempt_id=?", (attempt_id,))}


def _flag_count(conn, attempt_id):
    return conn.execute(
        "SELECT COUNT(*) AS c FROM attempt_review_flags WHERE attempt_id=?",
        (attempt_id,)).fetchone()["c"]


def _assert_attempt_coherent(conn, attempt_id):
    """The CC-006 acceptance invariant: saved item correctness and attempt
    aggregates agree whatever the race outcome. A graded terminal attempt
    always matches a regrade of its saved items against the frozen
    snapshot; in_progress/abandoned attempts never claim an aggregate."""
    row = _attempt(conn, attempt_id)
    if row["status"] in ("in_progress", "abandoned"):
        assert row["submitted_at"] is None
        assert row["score"] is None
        assert row["answered"] is None
        return row
    snap = _snapshot(conn, attempt_id)
    items = list(conn.execute(
        "SELECT qid, selected, correct_flag FROM attempt_items"
        " WHERE attempt_id=?", (attempt_id,)))
    n_correct = sum(1 for i in items
                    if i["selected"] and i["selected"] == snap[i["qid"]]["correct"])
    n_answered = sum(1 for i in items if i["selected"] is not None)
    assert row["score"] == n_correct, (row["score"], n_correct)
    assert row["answered"] == n_answered, (row["answered"], n_answered)
    for i in items:
        expected = (None if i["selected"] is None
                    else int(i["selected"] == snap[i["qid"]]["correct"]))
        assert i["correct_flag"] == expected, (
            i["qid"], i["selected"], i["correct_flag"], expected)
    assert _flag_count(conn, attempt_id) == 0
    return row


# ------------------------------------------- competing terminal transitions
# The transition runs against the current codebase's mechanism at any point
# in time: the shared lifecycle service when present, the pre-service
# mark_stale_attempt/grade_attempt behavior otherwise — this keeps the
# probes collectable (and honest) before and after the implementation.

def _transition_abandon(profile_id):
    def run(conn):
        try:
            import attempt_lifecycle as al
            return al.abandon_active_attempts(conn, profile_id)
        except ImportError:
            app_mod.mark_stale_attempt(conn, profile_id)
            return 1
    return run


def _transition_complete(attempt_id):
    def run(conn):
        try:
            import attempt_lifecycle as al
            return al.complete_attempt(conn, attempt_id)
        except ImportError:
            row = conn.execute("SELECT * FROM attempts WHERE id=?",
                               (attempt_id,)).fetchone()
            try:
                # Legacy grade_attempt is a plain writer; its commit is the
                # caller's responsibility — commit here so the simulated
                # worker's completion actually lands.
                return app_mod.grade_attempt(conn, row)
            finally:
                conn.commit()
    return run


# --------------------------------------------------------------------- races

def test_delayed_answer_cannot_mutate_completed_attempt(tmp_path, monkeypatch):
    """Issue #22 probe 1: an autosaved answer suspended mid-request while a
    concurrent submit grades and completes the attempt may never land on
    the completed attempt without regrade — selections and graded
    aggregates must agree."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="race-answer-done@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        qids = sorted(snap)
        q0, q1 = qids[0], qids[1]
    _answer(c, aid, q0, snap[q0]["correct"], 0)

    with _SecondWorkerRace(_ROUTE_ATTEMPT_READ) as race:
        thread_result = {}

        def delayed_save():
            thread_result["resp"] = _answer(c, aid, q1, "B", 1)

        worker = threading.Thread(target=delayed_save)
        worker.start()
        try:
            result, request_first = race.competing_transition(
                _transition_complete(aid))
        finally:
            worker.join(45.0)
            assert not worker.is_alive(), "answer request hung"

    if request_first:
        # The competing submit could not run during the suspended autosave —
        # the save's own transaction serialized first and the later grading
        # included the last answer. A consistent completed result.
        assert thread_result["resp"].status_code == 200
        assert result is not None
    else:
        # The submit committed while the autosave was suspended before any
        # write: the exam was already over, so the save must have been
        # refused — no silent mutation of a graded attempt.
        assert thread_result["resp"].status_code == 409
        assert result is not None
    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
        items = _items(conn, aid)
    assert final["status"] == "completed"
    if not request_first:
        assert items[q1]["selected"] is None


def test_delayed_answer_cannot_mutate_abandoned_attempt(tmp_path, monkeypatch):
    """A delayed autosave must not mutate an attempt a concurrent worker has
    abandoned while the save was suspended."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="race-answer-abandoned@example.com")
    att = _start_mock(c)
    aid = att["id"]
    profile_id = att["profile_id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        qids = sorted(snap)
        q1 = qids[1]

    with _SecondWorkerRace(_ROUTE_ATTEMPT_READ) as race:
        thread_result = {}

        def delayed_save():
            thread_result["resp"] = _answer(c, aid, q1, "C", 1)

        worker = threading.Thread(target=delayed_save)
        worker.start()
        try:
            _result, request_first = race.competing_transition(
                _transition_abandon(profile_id))
        finally:
            worker.join(45.0)
            assert not worker.is_alive(), "answer request hung"

    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
        items = _items(conn, aid)
    assert final["status"] == "abandoned"
    if request_first:
        # Save serialized first (its transaction owned the write lock);
        # abandonment applied after to the attempt as last saved.
        assert thread_result["resp"].status_code == 200
    else:
        # Abandonment committed during the suspension: the save was refused.
        assert thread_result["resp"].status_code == 409
        assert items[q1]["selected"] is None


def test_delayed_submit_cannot_resurrect_abandoned_attempt(tmp_path,
                                                           monkeypatch):
    """Issue #22 probe 2: a delayed submit must never bring an abandoned
    attempt back as a graded completed exam — no completion, no
    reconciliation of unsaved answers, no aggregate."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="race-submit-abandon@example.com")
    att = _start_mock(c)
    aid = att["id"]
    profile_id = att["profile_id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0, q1 = sorted(snap)[:2]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    _flag(c, aid, q0)

    submit_payload = {"csrf_token": _csrf(c), "auto": "1",
                      "qid": [q1], "choice": ["B"], "position": ["1"]}

    with _SecondWorkerRace(_ROUTE_ATTEMPT_READ) as race:
        thread_result = {}

        def delayed_submit():
            thread_result["resp"] = c.post(f"/mock/{aid}/submit",
                                           data=submit_payload)

        worker = threading.Thread(target=delayed_submit)
        worker.start()
        try:
            result, request_first = race.competing_transition(
                _transition_abandon(profile_id))
        finally:
            worker.join(45.0)
            assert not worker.is_alive(), "submit request hung"

    if request_first:
        # The abandonment could not interleave: the submit's transaction
        # serialized first, so its completion is legitimate and consistent;
        # the competing abandon then found nothing left in_progress.
        assert thread_result["resp"].status_code == 302
        assert result == 0
    else:
        # The abandonment committed while the submit was suspended: the
        # submit must not have graded or reconciled anything.
        assert thread_result["resp"].status_code == 302
    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
        items = _items(conn, aid)
    if request_first:
        assert final["status"] == "completed"
        assert final["submitted_at"] is not None
    else:
        assert final["status"] == "abandoned"
        assert final["submitted_at"] is None
        assert final["score"] is None
        assert items[q1]["selected"] is None
        assert _flag_count(conn, aid) == 0


def test_expiry_sweep_cannot_resurrect_abandoned_attempt(tmp_path,
                                                         monkeypatch):
    """A request-time grade of an expired attempt must not rescore an
    attempt a concurrent worker already abandoned: the sweep re-checks the
    attempt's status inside its own transition instead of trusting the
    candidate list it fetched."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="race-sweep-abandon@example.com")
    att = _start_mock(c)
    aid = att["id"]
    profile_id = att["profile_id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0 = sorted(snap)[0]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    with db_mod.connect() as conn:
        conn.execute("UPDATE attempts SET deadline=? WHERE id=?",
                     (time.time() - 3600, aid))
        conn.commit()

    with _SecondWorkerRace(_SWEEP_READ) as race:
        thread_result = {}

        def sweeping_request():
            thread_result["resp"] = c.get("/app")

        worker = threading.Thread(target=sweeping_request)
        worker.start()
        try:
            result, request_first = race.competing_transition(
                _transition_abandon(profile_id))
        finally:
            worker.join(45.0)
            assert not worker.is_alive(), "sweep request hung"

    # The sweep's candidate read sits outside its transition: whichever
    # worker's transition ran first owns the terminal state.
    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
        items = _items(conn, aid)
    if request_first:
        # The attempt was still in_progress under the sweep's transition
        # (the abandon had to wait): expiry grading with the saved answer is
        # the legitimate outcome.
        assert final["status"] == "completed"
        assert final["score"] == 1
    else:
        # The abandon committed while the sweep was suspended: the sweep
        # must have skipped the abandoned row entirely — no resurrect.
        assert final["status"] == "abandoned"
        assert final["submitted_at"] is None
        assert final["score"] is None
        for item in items.values():
            assert item["correct_flag"] is None


def test_delayed_flag_save_cannot_resurrect_flags(tmp_path, monkeypatch):
    """A delayed flag save must not recreate review state for an attempt
    that a concurrent submit already completed (flag cleanup is part of the
    same serialized terminal transition)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="race-flag-done@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0, q1 = sorted(snap)[:2]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    _flag(c, aid, q0)

    with _SecondWorkerRace(_ROUTE_ATTEMPT_READ) as race:
        thread_result = {}

        def delayed_flag():
            thread_result["resp"] = _flag(c, aid, q1, "1")

        worker = threading.Thread(target=delayed_flag)
        worker.start()
        try:
            _result, request_first = race.competing_transition(
                _transition_complete(aid))
        finally:
            worker.join(45.0)
            assert not worker.is_alive(), "flag request hung"

    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
    assert final["status"] == "completed"
    if request_first:
        # Flag save serialized first (live attempt at its check); the
        # competing completion then cleaned up the flag within its terminal
        # transition.
        assert thread_result["resp"].status_code == 200
    else:
        assert thread_result["resp"].status_code == 409
    # Either serialization: a completed attempt carries no review flags.
    with db_mod.connect() as conn:
        assert _flag_count(conn, aid) == 0


# ------------------------------------------------- sequential behavior pins

def test_grace_constant_and_service_surface():
    """The 30-second server grace is preserved and owned by the lifecycle
    service; app.py re-exports it."""
    import attempt_lifecycle as al
    assert app_mod.DEADLINE_GRACE_S == al.DEADLINE_GRACE_S == 30


def test_manual_submit_grades_saved_state_and_never_rescores(tmp_path,
                                                             monkeypatch):
    """Manual submission grades the reconciled saved state coherently, then
    a second submit of the completed attempt is a no-op redirect."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="submit-coherent@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0, q1 = sorted(snap)[:2]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    _answer(c, aid, q1, "A", 1)
    _flag(c, aid, q0)

    resp = c.post(
        f"/mock/{aid}/submit",
        data={"csrf_token": _csrf(c),
              "qid": [q0, q1],
              "choice": [snap[q0]["correct"], "A"],
              "position": ["0", "1"]})
    assert resp.status_code == 302
    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
    assert final["status"] == "completed"
    assert final["score"] == 1 + int("A" == snap[q1]["correct"])
    assert final["answered"] == 2

    before = (final["score"], final["answered"], final["submitted_at"])
    resp2 = c.post(f"/mock/{aid}/submit",
                   data={"csrf_token": _csrf(c)})
    assert resp2.status_code == 302
    with db_mod.connect() as conn:
        after = _attempt(conn, aid)
    assert (after["score"], after["answered"],
            after["submitted_at"]) == before


def test_expiry_sweep_respects_grace_and_grades_consistently(tmp_path,
                                                             monkeypatch):
    """Deadline+grace: an attempt inside the 30s grace is not swept; past
    grace the next authenticated request grades it from saved answers,
    with agreeing aggregates."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="sweep-grace@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0, q1 = sorted(snap)[:2]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    _answer(c, aid, q1, "D", 1)
    # The sweep runs on every authenticated request (login_required); the
    # take page is the one request that does not abandon the attempt.
    with db_mod.connect() as conn:
        conn.execute("UPDATE attempts SET deadline=? WHERE id=?",
                     (time.time() - 10, aid))
        conn.commit()
    c.get(f"/mock/{aid}")
    with db_mod.connect() as conn:
        assert _attempt(conn, aid)["status"] == "in_progress"
    with db_mod.connect() as conn:
        conn.execute("UPDATE attempts SET deadline=? WHERE id=?",
                     (time.time() - 31, aid))
        conn.commit()
    c.get(f"/mock/{aid}")
    with db_mod.connect() as conn:
        final = _assert_attempt_coherent(conn, aid)
    assert final["status"] == "completed"
    assert final["score"] == (int("D" == snap[q1]["correct"]) + 1)
    assert final["answered"] == 2


def test_abandoned_attempt_terminal_and_not_resumable(tmp_path, monkeypatch):
    """Abandonment is terminal: the take page refuses, no route or direct
    completion can resurrect it, and its review flags are discarded."""
    import attempt_lifecycle as al
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="abandon-terminal@example.com")
    att = _start_mock(c)
    aid = att["id"]
    profile_id = att["profile_id"]
    with db_mod.connect() as conn:
        q0 = sorted(_snapshot(conn, aid))[0]
    _answer(c, aid, q0, "A", 0)
    _flag(c, aid, q0)

    c.get("/history")  # navigation abandons the in-progress attempt
    assert c.get(f"/mock/{aid}").status_code == 302

    with db_mod.connect() as conn:
        row = _attempt(conn, aid)
        assert row["status"] == "abandoned"
        assert _flag_count(conn, aid) == 0
        assert al.complete_attempt(conn, aid) is None
        assert _attempt(conn, aid)["status"] == "abandoned"
        assert al.abandon_active_attempts(conn, profile_id) == 0
    assert _answer(c, aid, q0, "B", 0).status_code == 409
    assert _flag(c, aid, q0, "0").status_code == 409
    submit = c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c)})
    assert submit.status_code == 302
    with db_mod.connect() as conn:
        row = _attempt(conn, aid)
        assert row["status"] == "abandoned"
        assert row["score"] is None and row["submitted_at"] is None


def test_view_and_flag_validation_preserved(tmp_path, monkeypatch):
    """View acknowledgement and flag writes keep their contract checks:
    owned attempt, item membership, in_progress, pre-deadline — and the
    deadline rejection still happens without a strict deadline on the
    answer route (grace + sweep semantics unchanged)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="validation-preserved@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0 = sorted(snap)[0]
        conn.execute("UPDATE attempts SET deadline=? WHERE id=?",
                     (time.time() - 1, aid))
        conn.commit()
    assert _flag(c, aid, q0).status_code == 409
    assert c.post(f"/mock/{aid}/view",
                  data={"csrf_token": _csrf(c), "qid": q0}).status_code == 409
    # Answer route keeps in_progress membership only (no strict deadline):
    assert _answer(c, aid, q0, "A", 0).status_code == 200
    with db_mod.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM question_views WHERE profile_id=?"
            " AND qid=?", (att["profile_id"], q0)).fetchone()["c"] == 0
        assert _items(conn, aid)[q0]["selected"] == "A"

    c.get("/mock")  # restart: abandonment by mock home, then a fresh attempt
    att2 = _start_mock(c)
    aid2 = att2["id"]
    with db_mod.connect() as conn:
        q0b = sorted(_snapshot(conn, aid2))[0]
    bad = c.post(f"/mock/{aid2}/view",
                 data={"csrf_token": _csrf(c), "qid": "not-an-item"})
    assert bad.status_code == 400
    bad_flag = c.post(f"/mock/{aid2}/flag",
                      data={"csrf_token": _csrf(c), "qid": q0b,
                            "flagged": "maybe"})
    assert bad_flag.status_code == 400
    bad_choice = _answer(c, aid2, q0b, "E", 0)
    assert bad_choice.status_code == 400
    with db_mod.connect() as conn:
        assert _items(conn, aid2)[q0b]["selected"] is None
        assert _attempt(conn, aid2)["status"] == "in_progress"


def test_lifecycle_service_guarded_api(tmp_path, monkeypatch):
    """The shared service owns its transitions: completion re-checks inside
    the transaction and is a no-op on terminal attempts; abandonment is
    idempotent and returns the number it transitioned."""
    import attempt_lifecycle as al
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="service-guarded@example.com")
    att = _start_mock(c)
    aid = att["id"]
    with db_mod.connect() as conn:
        snap = _snapshot(conn, aid)
        q0 = sorted(snap)[0]
    _answer(c, aid, q0, snap[q0]["correct"], 0)
    with db_mod.connect() as conn:
        conn.execute("UPDATE attempts SET deadline=? WHERE id=?",
                     (time.time() - 3600, aid))
        conn.commit()
    # Direct completion of the still-in_progress attempt applies and is
    # idempotent: a second completion writes nothing.
    with db_mod.connect() as conn:
        result = al.complete_attempt(conn, aid)
        assert result == (1, 1)
        submitted_at = _attempt(conn, aid)["submitted_at"]
        assert al.complete_attempt(conn, aid) is None
        assert _attempt(conn, aid)["submitted_at"] == submitted_at
        assert al.abandon_active_attempts(conn, att["profile_id"]) == 0
