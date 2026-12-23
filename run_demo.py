"""Run a loopback-only ClickCert demo built entirely from fictional data."""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time

from scripts.make_fixture import fixture_bank


def _demo_data():
    scenarios = {
        "1A": ("A team has agreed to a fictional workshop handoff. What records that agreement?",
               "Save the confirmed handoff note", "Archive the open task", "Reset the schedule", "Mark the task skipped"),
        "1B": ("A training exercise records a simulated incident. Which action adds it to the review queue?",
               "File a practice incident report", "Clear the practice timer", "Change the display theme", "Open a blank checklist"),
        "1C": ("A fictional project has a defined work limit. What should the simulator operator check before adding a task?",
               "The approved project scope", "The badge color", "The welcome message", "The size of the task icon"),
        "2A": ("A fictional reviewer helped draft an item. Which action makes that relationship clear to the practice team?",
               "Disclose the role before review", "Duplicate the draft", "Hide the revision date", "Change the item category"),
        "2B": ("A fictional training group needs to hand off tomorrow’s work. Which step preserves continuity?",
               "Record the next owner and action", "Delete the remaining checklist", "Remove the due date", "Start an unrelated task"),
        "2C": ("A practice workshop changes its stated fee. Which update leaves the clearest record?",
               "Publish the new amount and effective date", "Change the icon only", "Delete the pricing notes", "Keep both amounts unlabeled"),
    }
    bank = fixture_bank()
    bank["bank_version"] = "SHOWCASE-SYNTHETIC"
    for item in bank["items"]:
        stem, good, *others = scenarios[item["section"]]
        wrong = iter(others)
        item.update(stem=f"Synthetic demo · {stem}",
                    options={key: good if key == item["correct"] else next(wrong) for key in "ABCD"},
                    rationale=f"In this fictional workflow, the expected action is: {good.lower()}. This is not exam guidance.",
                    source_reference="Fictional training example · no source material")
    return bank


def _seed(conn, data_file, bank):
    import analytics
    import attempt_lifecycle
    import db
    import importer

    digest, _, _ = importer.import_bank(str(data_file), conn)
    pid = db.create_user(conn, "learner@example.invalid", None, "Demo", "Learner")
    db.set_subscription_active(conn, pid, True)
    questions = analytics.snapshot_for(conn, digest, [q["id"] for q in bank["items"]])
    now = time.time()
    conn.execute("UPDATE prefs SET exam_date=? WHERE profile_id=?", (now + 18 * 86400, pid))
    for index, q in enumerate(questions):
        correct = index % (2 if q["section"] == "1C" else 5) != 0
        choice = q["correct"] if correct else next(letter for letter in "ABCD" if letter != q["correct"])
        conn.execute("""INSERT INTO practice_events
                     (profile_id, bank_hash, qid, section, domain, topic, outcome, selected, created_at)
                     VALUES (?,?,?,?,?,?,?,?,?)""",
                     (pid, digest, q["id"], q["section"], q["domain"], q["topic"],
                      "correct" if correct else "incorrect", choice, now - (4 - index % 5) * 86400 - index * 60))
    snapshot = json.dumps({"bank_hash": digest, "questions": questions})
    for days_ago, correct, duration in [(8, 49, 4500), (5, 54, 4320), (2, 59, 4030)]:
        end = now - days_ago * 86400
        start = end - duration
        attempt = conn.execute("""INSERT INTO attempts
            (profile_id, mode, status, started_at, deadline, bank_hash, snapshot_json)
            VALUES (?, 'mock', 'in_progress', ?, ?, ?, ?)""",
            (pid, start, start + analytics.MOCK_MINUTES * 60, digest, snapshot)).lastrowid
        for pos, q in enumerate(questions, start=1):
            choice = q["correct"] if pos <= correct else next(letter for letter in "ABCD" if letter != q["correct"])
            if pos > len(questions) - 3:
                choice = None
            conn.execute("INSERT INTO attempt_items (attempt_id, qid, position, selected) VALUES (?,?,?,?)",
                         (attempt, q["id"], pos, choice))
        conn.commit()
        attempt_lifecycle.complete_attempt(conn, attempt, now=end)
    return pid


@contextmanager
def demo_application():
    """Set isolation before the Flask import. Run only in a fresh process."""
    with TemporaryDirectory(prefix="clickcert-showcase-") as directory:
        for key in tuple(os.environ):
            if key.startswith(("LCSW", "STRIPE_", "RESEND_", "MAIL_")):
                del os.environ[key]
        scratch = Path(directory)
        os.environ.update(LCSW_SHOWCASE="1", LCSW_DB_PATH=str(scratch / "demo.sqlite3"),
                          LCSW_SOURCES_DIR=str(scratch), LCSW_SECRET_KEY=secrets.token_urlsafe(32))
        import app as clickcert
        from flask import redirect, url_for

        data_file = scratch / "synthetic.json"
        bank = _demo_data()
        data_file.write_text(json.dumps(bank), encoding="utf-8")
        with closing(clickcert.connect()) as conn:
            clickcert.ensure_ready(conn)
            pid = _seed(conn, data_file, bank)
        clickcert.app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]

        @clickcert.app.get("/_showcase/start")
        def showcase_start():
            return clickcert._start_session(redirect(url_for("home")), clickcert.get_db(), pid)

        @clickcert.app.after_request
        def keep_demo_local(response):
            # The demo is safe to explore using an unconfigured app; also
            # prevent external loads from the browser (e.g. hosted fonts).
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "worker-src 'self' blob:; form-action 'self'; frame-ancestors 'none'")
            response.headers["Cache-Control"] = "no-store"
            return response

        yield clickcert.app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    from werkzeug.serving import make_server

    with demo_application() as demo, make_server("127.0.0.1", args.port, demo, threaded=True) as server:
        print(f"Synthetic demo: http://127.0.0.1:{server.server_port}/_showcase/start", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
