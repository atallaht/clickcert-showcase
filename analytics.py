#!/usr/bin/env python3
"""Deterministic scoring and analytics. No LLM is called at runtime.

Design constraints (RESEARCH-AND-DESIGN.md §1.3):
- every percentage is reported with its counts;
- sections with < MIN_SAMPLE answered items show "insufficient data";
- suggestions come only from observed incorrect answers, ranked
  deterministically (incorrect count desc, attempts desc, section asc).
"""
import json
import random
from itertools import chain

MIN_SAMPLE = 5
SECTIONS = ["1A", "1B", "1C", "2A", "2B", "2C"]
SECTION_NAMES = {
    "1A": "1A. Consent, Confidentiality, and Privilege",
    "1B": "1B. Limits to Confidentiality and Mandated Reporting",
    "1C": "1C. Legal Standards for Professional Practice",
    "2A": "2A. Professional Competence and Integrity",
    "2B": "2B. Responsibility to Clients and Social Work Relationships",
    "2C": "2C. Practice Policies and Professional Responsibilities",
}
MOCK_QUOTAS = {"1A": 12, "1B": 12, "1C": 9, "2A": 12, "2B": 18, "2C": 12}
MOCK_TOTAL = 75
MOCK_MINUTES = 90


def saved_exam_date(conn, profile_id):
    """Read the profile's saved exam date, or None when prefs are absent."""
    row = conn.execute("SELECT * FROM prefs WHERE profile_id=?", (profile_id,)).fetchone()
    return row['exam_date'] if row else None


def latest_mock_breakdown(conn, profile_id, attempt_id):
    """Immutable breakdown inputs for an owned completed mock, or None.

    Use the /results retrieval contract; never fetch items before ownership.
    Legacy snapshots stored their questions directly as a JSON list.
    """
    row = conn.execute("SELECT * FROM attempts WHERE id=? AND profile_id=?",
                       (attempt_id, profile_id)).fetchone()
    if not row or row['status'] != 'completed':
        return None
    snapshot = json.loads(row['snapshot_json'])
    if isinstance(snapshot, list):
        snapshot = {'questions': snapshot}
    items = conn.execute("SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position",
                         (attempt_id,)).fetchall()
    return dict(snapshot=snapshot, items=[dict(it) for it in items])


def pct(correct, attempted):
    return round(100.0 * correct / attempted, 1) if attempted else None


def bucket_stats(events):
    """events: list of dicts with keys correct(bool) answered(bool)."""
    answered = [e for e in events if e.get("answered")]
    correct = sum(1 for e in answered if e["correct"])
    return {"attempted": len(answered), "correct": correct,
            "pct": pct(correct, len(answered))}


def score_attempt(attempt, items):
    """items: attempt_items rows joined to snapshot questions."""
    answered = [i for i in items if i["selected"]]
    correct = sum(1 for i in answered if i["correct_flag"])
    return {
        "score": correct,
        "answered": len(answered),
        "unanswered": attempt["total"] - len(answered),
        "total": attempt["total"],
        "pct": pct(correct, attempt["total"]),
    }


def attempt_breakdown(snapshot, items):
    """Per-domain and per-section stats for one mock attempt."""
    snap = {q["id"]: q for q in snapshot["questions"]}
    domains = {"Law": [], "Ethics": []}
    sections = {s: [] for s in SECTIONS}
    for it in items:
        q = snap.get(it["qid"])
        if not q:
            continue
        ev = {"answered": bool(it["selected"]),
              "correct": bool(it["correct_flag"])}
        domains[q["domain"]].append(ev)
        sections[q["section"]].append(ev)
    return {
        "by_domain": {d: bucket_stats(v) for d, v in domains.items()},
        "by_section": {s: dict(bucket_stats(v), name=SECTION_NAMES[s],
                               n_items=len(v)) for s, v in sections.items()},
    }


def stored_practice_breakdown(conn, profile_id, bank_hash):
    """Stream the fields used by Analytics, preserving its empty state."""
    events = conn.execute(
        "SELECT outcome, domain, section, topic FROM practice_events "
        "WHERE profile_id=? AND bank_hash=?", (profile_id, bank_hash))
    first = next(events, None)
    return practice_breakdown(chain((first,), events)) if first is not None else None


def practice_breakdown(events):
    """Accumulate counts per bucket, without retaining individual events."""
    def bucket():
        return {'attempted': 0, 'correct': 0, 'skipped': 0}

    def stats(b):
        return {'attempted': b['attempted'], 'correct': b['correct'],
                'pct': pct(b['correct'], b['attempted'])}

    domains = {d: bucket() for d in ('Law', 'Ethics')}
    sections = {s: bucket() for s in SECTIONS}
    topics = {}
    for ev in events:
        topic = ev['topic']
        if topic not in topics:
            topics[topic] = bucket()
        outcome = ev['outcome']
        for b in (domains[ev['domain']], sections[ev['section']], topics[topic]):
            if outcome == 'skipped':
                b['skipped'] += 1
            else:
                b['attempted'] += 1
                b['correct'] += outcome == 'correct'
    return {
        "by_domain": {d: dict(stats(v), skipped=v['skipped']) for d, v in domains.items()},
        "by_section": {s: dict(stats(v), name=SECTION_NAMES[s],
                               n_items=v['attempted'] + v['skipped']) for s, v in sections.items()},
        "by_topic": {t: stats(v) for t, v in topics.items()},
        "skipped_total": sum(v['skipped'] for v in domains.values()),
    }


def study_suggestions(section_stats, topic_stats=None, min_sample=MIN_SAMPLE):
    """Deterministic, evidence-based suggestions from observed incorrect answers.

    Only sections/topics with >= min_sample answered items are suggested.
    Ranked by (incorrect desc, attempted desc, name asc).
    """
    cands = []
    for key, st in section_stats.items():
        incorrect = st["attempted"] - st["correct"]
        if st["attempted"] >= min_sample and incorrect > 0:
            cands.append({
                "scope": "section", "key": key, "name": st.get("name", key),
                "attempted": st["attempted"], "correct": st["correct"],
                "incorrect": incorrect,
            })
    if topic_stats:
        for topic, st in topic_stats.items():
            incorrect = st["attempted"] - st["correct"]
            if st["attempted"] >= min_sample and incorrect > 0:
                cands.append({
                    "scope": "topic", "key": topic, "name": topic,
                    "attempted": st["attempted"], "correct": st["correct"],
                    "incorrect": incorrect,
                })
    cands.sort(key=lambda c: (-c["incorrect"], -c["attempted"], c["name"]))
    for c in cands:
        c["evidence"] = (f"{c['correct']} correct of {c['attempted']} attempted "
                         f"({pct(c['correct'], c['attempted']) if c['attempted'] else '—'}%)")
        c["note"] = ("Insufficient data for a reliable weakness label."
                     if c["attempted"] < min_sample else
                     "Based on your answered questions in this area.")
    return cands


def quota_shortfall(bank_counts):
    """bank_counts: {section: n}. Returns list of (section, have, need) shortfalls."""
    return [(s, bank_counts.get(s, 0), MOCK_QUOTAS[s])
            for s in SECTIONS if bank_counts.get(s, 0) < MOCK_QUOTAS[s]]


def select_mock_questions(conn, bank_hash, profile_id=None, *, rng=None):
    """Random unseen-first sample within each exact section quota.

    Historical practice events prove exposure; allocation alone never does.
    A shortfall means an exam cannot start. Selection does not record views.
    """
    rng = rng or random.SystemRandom()
    seen = {r['qid'] for r in conn.execute(
        'SELECT qid FROM question_views WHERE profile_id=? '
        'UNION SELECT qid FROM practice_events WHERE profile_id=? '
        'UNION SELECT i.qid FROM attempt_items i JOIN attempts a ON a.id=i.attempt_id '
        'WHERE a.profile_id=? AND i.selected IS NOT NULL', (profile_id, profile_id, profile_id))}
    shortfall = []
    chosen = []
    for s in SECTIONS:
        rows = conn.execute(
            "SELECT qid FROM question_bank WHERE bank_hash = ? AND section = ?",
            (bank_hash, s),
        ).fetchall()
        qids = [r["qid"] for r in rows]
        quota = MOCK_QUOTAS[s]
        if len(qids) < quota:
            shortfall.append((s, len(qids), quota))
            continue
        unseen = [qid for qid in qids if qid not in seen]
        selected = rng.sample(unseen, min(quota, len(unseen)))
        if len(selected) < quota:
            selected.extend(rng.sample([qid for qid in qids if qid in seen], quota - len(selected)))
        chosen.extend(selected)
    rng.shuffle(chosen)
    return chosen, shortfall


def snapshot_for(conn, bank_hash, qids):
    """Exact immutable active-bank members, including revision identity."""
    if not qids:
        return []
    rows = conn.execute(
        "SELECT m.qid,r.* FROM bank_memberships m JOIN question_revisions r ON r.id=m.revision_id "
        f"WHERE m.bank_hash=? AND m.qid IN ({','.join('?' * len(qids))})",
        [bank_hash] + list(qids)).fetchall()
    by_id = {r['qid']:r for r in rows}
    return [dict(json.loads(by_id[qid]['snapshot_json']), revision_id=by_id[qid]['id'],
                 revision_version=by_id[qid]['version'],content_fingerprint=by_id[qid]['fingerprint'],
                 bank_hash=bank_hash) for qid in qids]