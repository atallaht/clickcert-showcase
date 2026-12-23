#!/usr/bin/env python3
"""Shared attempt-lifecycle service (issue #22 / CC-006).

Every writer of mock attempt state — the answer autosave, review-flag
saves, view acknowledgements, manual/deadline submission, the profile
request-time deadline sweep and abandonment on navigation/logout/start —
comes through this module, so the status check, the guarded write and any
terminal transition share one BEGIN IMMEDIATE transaction. SQLite allows a
single writer at a time: a transition therefore can never interleave with
another worker's submit/expire/abandon, and terminal states can never be
overwritten — completion and abandonment are guarded conditional writes
(`WHERE ... AND status='in_progress'`) re-verified once the write lock is
held, and item/flag mutations happen only while the attempt still reads
in_progress under that same lock.

No schema changes: attempts.status is CHECK-constrained to
in_progress/completed/abandoned and each transition guards on that value.

Route-facing outcomes stay compatible with the pre-service mock routes:
unknown, foreign or non-in_progress attempts answer "abandoned" (the route
renders 409 {"status": "abandoned"}), and an unknown item or malformed
payload answers "invalid" (the route aborts 400 as before). Grading keeps
its math and grace; abandoning keeps "only in_progress attempts, with
their review flags, transition". Nothing here reads or writes client
input beyond what the routes already passed.
"""
import contextlib
import json
import sqlite3
import time

# Server-side network grace for deadline grading: the same 30-second window
# mock_submit and the request-time sweep always applied. Owned here so the
# service enforces the timing contract; app.py re-exports it.
DEADLINE_GRACE_S = 30

_BEGIN_ATTEMPTS = 5


def begin_write(conn, attempts=_BEGIN_ATTEMPTS):
    """BEGIN IMMEDIATE, briefly retrying if the write lock is momentarily
    held — the same semantics as db._begin_write. Inside an existing
    transaction this is a no-op so a composed transition uses the caller's
    transaction; the matching commit then ends that whole transaction."""
    delay = 0.2
    for attempt in range(attempts):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "within a transaction" in msg:
                return  # already inside one: use it
            if "locked" not in msg and "busy" not in msg:
                raise
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


@contextlib.contextmanager
def write_once(conn):
    """Own one attempt transition: acquire the SQLite write lock (BEGIN
    IMMEDIATE), verify and mutate, commit on exit; roll back on error so a
    failed transition never publishes partial state. write_once is the
    outermost transaction owner — compose operations by passing one
    transaction's work through a single write_once (as mock_submit does),
    not by nesting."""
    begin_write(conn)
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def owned_in_progress(conn, attempt_id, profile_id, *, enforce_deadline=False,
                      now=None):
    """Owned, still-open attempt row under the caller's held write
    transaction. None when the attempt is unknown, foreign, no longer
    in_progress or — for view acknowledgements and flag writes — at/past
    its deadline (their pre-deadline validation). The re-read inside the
    lock is what makes a delayed request see a concurrent submit/sweep/
    abandonment instead of a stale client-side impression."""
    row = conn.execute(
        "SELECT * FROM attempts WHERE id=? AND profile_id=?",
        (attempt_id, profile_id)).fetchone()
    if row is None or row["status"] != "in_progress":
        return None
    if enforce_deadline and time.time() >= row["deadline"]:
        return None
    return row


def save_answer(conn, attempt_id, profile_id, qid, choice):
    """Autosave one selected choice as a transaction-owned guarded write.
    Returns "saved", "abandoned" (terminal/foreign attempt: nothing was
    written) or "invalid" (bad choice letter or unknown item)."""
    with write_once(conn):
        if owned_in_progress(conn, attempt_id, profile_id) is None:
            return "abandoned"
        if choice not in ("A", "B", "C", "D"):
            return "invalid"
        updated = conn.execute(
            "UPDATE attempt_items SET selected=? WHERE attempt_id=? AND qid=?",
            (choice, attempt_id, qid))
        if not updated.rowcount:
            return "invalid"
    return "saved"


def save_flag(conn, attempt_id, profile_id, qid, flagged):
    """Set or clear one review flag, transaction-owned and guarded like the
    answer save (plus the pre-deadline check the flag route keeps)."""
    with write_once(conn):
        if owned_in_progress(conn, attempt_id, profile_id,
                             enforce_deadline=True) is None:
            return "abandoned"
        if flagged not in ("0", "1") or not conn.execute(
                "SELECT 1 FROM attempt_items WHERE attempt_id=? AND qid=?",
                (attempt_id, qid)).fetchone():
            return "invalid"
        if flagged == "1":
            conn.execute(
                "INSERT OR IGNORE INTO attempt_review_flags (attempt_id, qid)"
                " VALUES (?,?)", (attempt_id, qid))
        else:
            conn.execute(
                "DELETE FROM attempt_review_flags WHERE attempt_id=? AND qid=?",
                (attempt_id, qid))
    return "saved"


def record_view(conn, attempt_id, profile_id, qid):
    """Record one view acknowledgement (exposure evidence), transaction-
    owned with the same owned/in_progress/pre-deadline validation."""
    with write_once(conn):
        if owned_in_progress(conn, attempt_id, profile_id,
                             enforce_deadline=True) is None:
            return "abandoned"
        if not conn.execute(
                "SELECT 1 FROM attempt_items WHERE attempt_id=? AND qid=?",
                (attempt_id, qid)).fetchone():
            return "invalid"
        conn.execute(
            "INSERT OR IGNORE INTO question_views(profile_id,qid) VALUES(?,?)",
            (profile_id, qid))
    return "saved"


def grade_within_transaction(conn, attempt_id, now=None):
    """Terminal completion under the caller's held write transaction
    (mock_submit composes reconciliation + grade in one). Re-reads the
    attempt row, grades all saved items against the immutable snapshot and
    completes with a guarded conditional write. Returns (n_correct,
    n_answered), or None after writing nothing when the attempt is unknown
    or already terminal — a concurrent transition won, never a resurrect."""
    now = now if now is not None else time.time()
    row = conn.execute(
        "SELECT id, started_at, status, snapshot_json FROM attempts WHERE id=?",
        (attempt_id,)).fetchone()
    if row is None or row["status"] != "in_progress":
        return None
    snapshot = json.loads(row["snapshot_json"])
    snap = {q["id"]: q for q in snapshot["questions"]}
    items = conn.execute(
        "SELECT qid, selected FROM attempt_items WHERE attempt_id = ?",
        (attempt_id,)).fetchall()
    n_correct = 0
    n_answered = 0
    for it in items:
        q = snap.get(it["qid"])
        sel = it["selected"]
        flag = None if sel is None else int(sel == q["correct"])
        conn.execute(
            "UPDATE attempt_items SET correct_flag = ? WHERE attempt_id=? AND qid=?",
            (flag, attempt_id, it["qid"]))
        if sel is not None and flag is not None:
            n_answered += 1
            n_correct += flag
    cur = conn.execute(
        "UPDATE attempts SET status='completed', submitted_at=?, duration_s=?, "
        "score=?, answered=? WHERE id=? AND status='in_progress'",
        (now, int(now - row["started_at"]),
         n_correct, n_answered, attempt_id))
    conn.execute("DELETE FROM attempt_review_flags WHERE attempt_id=?",
                 (attempt_id,))
    if cur.rowcount != 1:  # impossible under the held lock: contract breach
        conn.rollback()
        raise RuntimeError(
            "attempt lifecycle: guarded completion changed no row "
            "(attempt %s) — caller must hold write_once" % attempt_id)
    return n_correct, n_answered


def complete_attempt(conn, attempt, now=None):
    """Transaction-owning guarded completion (deadline sweep and direct
    callers): one write lock covers the re-check, the grading and the
    terminal write. `attempt` is an attempt id or any row/dict with an
    "id". Returns (n_correct, n_answered) or None when the attempt is
    unknown or already terminal."""
    attempt_id = attempt["id"] if not isinstance(attempt, int) else attempt
    with write_once(conn):
        return grade_within_transaction(conn, attempt_id, now=now)


def abandon_active_attempts(conn, profile_id, now=None):
    """Terminal abandonment for the profile's in_progress attempts (the
    mark_stale_attempt contract: navigation away, logout, mock start).
    Under one write lock the transitions' review flags are discarded and
    the guarded update only reaches rows still in_progress, so an attempt
    completed concurrently by a submit or the deadline sweep is left as it
    is. Returns the number abandoned."""
    with write_once(conn):
        conn.execute(
            "DELETE FROM attempt_review_flags WHERE attempt_id IN "
            "(SELECT id FROM attempts WHERE profile_id=? AND status='in_progress')",
            (profile_id,))
        cur = conn.execute(
            "UPDATE attempts SET status = 'abandoned' "
            "WHERE profile_id = ? AND status = 'in_progress'", (profile_id,))
    return cur.rowcount


def sweep_expired(conn, profile_id, grace=DEADLINE_GRACE_S, now=None):
    """P0 exam-integrity sweep: grade this profile's in_progress attempts
    whose deadline (+grace) passed, on the next authenticated request (no
    daemon). The candidate read is only an index check; each grade is its
    own transaction-owned guarded transition that re-checks status under
    the write lock, so a row abandoned or graded by another worker after
    this SELECT is skipped — never resurrected or rescored. Returns the
    number of attempts graded by this call."""
    now = now if now is not None else time.time()
    rows = conn.execute(
        "SELECT * FROM attempts WHERE profile_id = ? AND status = 'in_progress' "
        "AND deadline < ?",
        (profile_id, now - grace)).fetchall()
    graded = 0
    for row in rows:
        if complete_attempt(conn, row["id"], now=now) is not None:
            graded += 1
    return graded
