"""Deterministic free sample. Never writes question content.

The free sample is a *declared* set of questions, not a positional accident.
Each bank export may carry a per-item ``"free": 1`` flag; that flag is
stored as immutable bank-membership metadata (never as content, so it cannot
change a bank hash or create a content revision) and is the authority for
which questions a free learner may practise.

Banks imported before the flag existed carry no ``free`` metadata, so
:func:`free_qids` falls back to the historical rule: the first MIN_SAMPLE
QIDs, lexicographically, within each official section. Both paths must
resolve to the same questions for a given program, otherwise a learner's
sample would change under them.

Progress is counted across banks by question id. A free learner answered
questions under one bank release keeps that credit when the active bank
changes, because the promise to the learner is that their saved history
survives. Only identical content counts: an event counts toward the sample
when the question's content fingerprint is the same in the event's bank and
in the active bank, so a *revised* question does not inherit credit for
answers given against the old wording.
"""
import json

from analytics import MIN_SAMPLE, SECTIONS, SECTION_NAMES


def _metadata_free_flag(metadata_json):
    """True when membership metadata marks the item as free-tier."""
    try:
        meta = json.loads(metadata_json) if metadata_json else {}
    except (TypeError, ValueError):
        return False
    return bool(meta.get("free"))


def _flagged_qids(conn, bank_hash):
    """QIDs the bank declares free via membership metadata (may be empty)."""
    rows = conn.execute(
        "SELECT m.qid, md.metadata_json FROM bank_memberships m "
        "JOIN bank_membership_metadata md "
        "  ON md.bank_hash = m.bank_hash AND md.qid = m.qid "
        "WHERE m.bank_hash = ?", (bank_hash,)).fetchall()
    return frozenset(r["qid"] for r in rows if _metadata_free_flag(r["metadata_json"]))


def _derived_qids(conn, bank_hash):
    """Historical rule: first MIN_SAMPLE QIDs per official section."""
    return frozenset(row["qid"] for section in SECTIONS for row in conn.execute(
        "SELECT qid FROM question_bank WHERE bank_hash=? AND section=? "
        "ORDER BY qid LIMIT ?", (bank_hash, section, MIN_SAMPLE)))


def free_qids(conn, bank_hash):
    """The free sample for a bank.

    A declared ``free`` flag wins; otherwise the historical derived rule
    applies, so banks imported before the flag existed keep working.

    A small bank contributes only available items; never borrow section
    slots. Lexicographic QID order deliberately fixes access, not practice
    priority.
    """
    flagged = _flagged_qids(conn, bank_hash)
    if flagged:
        return flagged
    return _derived_qids(conn, bank_hash)


def _answered_sample_qids(conn, profile_id, bank_hash, allowed):
    """QIDs of the free sample this profile actually answered.

    Counted across banks, but only where the answered content is identical
    to the active bank's content for that question, so a revised question
    does not inherit credit for the old wording.
    """
    if not allowed:
        return set()
    placeholders = ",".join("?" for _ in allowed)
    return {r["qid"] for r in conn.execute(
        "SELECT DISTINCT e.qid FROM practice_events e "
        "JOIN bank_memberships em ON em.bank_hash = e.bank_hash AND em.qid = e.qid "
        "JOIN bank_memberships am ON am.bank_hash = ? AND am.qid = e.qid "
        "WHERE e.profile_id = ? AND e.outcome IN ('correct','incorrect') "
        f"AND e.qid IN ({placeholders}) "
        # same content in the event's bank and in the active bank
        "AND em.revision_id = am.revision_id",
        (bank_hash, profile_id, *sorted(allowed)))}


def sample_progress(conn, profile_id, bank_hash):
    """Actual answers to distinct current sample items, not encounter coverage."""
    allowed = free_qids(conn, bank_hash)
    answered = _answered_sample_qids(conn, profile_id, bank_hash, allowed)
    target = MIN_SAMPLE * len(SECTIONS)
    per_section = {}
    if allowed:
        placeholders = ",".join("?" for _ in allowed)
        per_section = {r["section"]: r["n"] for r in conn.execute(
            "SELECT section, COUNT(*) AS n FROM question_bank "
            f"WHERE bank_hash=? AND qid IN ({placeholders}) GROUP BY section",
            (bank_hash, *sorted(allowed)))}
    # A bank whose sample cannot measure each section can never complete:
    # answer every available item in a sample deficient in any official
    # section and the dashboard still reports available/target honestly.
    # (The derived rule and the stamped releases both carry 5 per section,
    # so this only guards a hypothetically deficient declared sample — and
    # keeps the accuracy loop below total over every official section.)
    complete = (len(allowed) == target and answered == allowed
                and all(per_section.get(section, 0) >= MIN_SAMPLE
                        for section in SECTIONS))
    sections = []
    if complete:
        from analytics import SECTION_NAMES, pct
        from dashboard_metrics import SECTION_FLOOR_PCT
        placeholders = ",".join("?" for _ in allowed)
        rows = {r["section"]: r for r in conn.execute(
            "SELECT q.section, COUNT(*) AS answered, "
            "SUM(e.outcome='correct') AS correct FROM practice_events e "
            "JOIN bank_memberships em ON em.bank_hash = e.bank_hash AND em.qid = e.qid "
            "JOIN bank_memberships am ON am.bank_hash = ? AND am.qid = e.qid "
            "JOIN question_bank q ON q.bank_hash = ? AND q.qid = e.qid "
            "WHERE e.profile_id = ? AND e.outcome IN ('correct','incorrect') "
            f"AND e.qid IN ({placeholders}) "
            "AND em.revision_id = am.revision_id GROUP BY q.section",
            (bank_hash, bank_hash, profile_id, *sorted(allowed)))}
        for section in SECTIONS:
            row = rows[section]
            accuracy = pct(row["correct"], row["answered"])
            sections.append(dict(code=section, name=SECTION_NAMES[section],
                                 correct=row["correct"], answered=row["answered"],
                                 pct=accuracy, strength=accuracy is not None and accuracy >= SECTION_FLOOR_PCT))
    return dict(answered=len(answered), available=len(allowed), target=target,
                complete=complete, sections=sections)


def completed_sample(conn, profile_id, bank_hash):
    """Completion-cap page model (v1.7.8): per-section distinct answered and
    available counts for the capped surfaces.

    Rendered only after sample_progress reports complete; the counts are
    measured from the same revision-identical events, never assumed, so a
    future target change still renders honest rows.
    """
    allowed = free_qids(conn, bank_hash)
    answered = _answered_sample_qids(conn, profile_id, bank_hash, allowed)
    per_section = {}
    if allowed:
        ordered = sorted(allowed)
        placeholders = ",".join("?" for _ in ordered)
        for r in conn.execute(
                f"SELECT qid, section FROM question_bank "
                f"WHERE bank_hash=? AND qid IN ({placeholders})",
                (bank_hash, *ordered)):
            stats = per_section.setdefault(r["section"], {"available": 0, "answered": 0})
            stats["available"] += 1
            if r["qid"] in answered:
                stats["answered"] += 1
    sections = []
    for section in SECTIONS:
        stats = per_section.get(section)
        if not stats:
            continue
        name = SECTION_NAMES[section]
        sections.append(dict(code=section,
                             name=name.split('. ', 1)[1] if '. ' in name else name,
                             answered=stats["answered"], available=stats["available"]))
    return dict(answered=len(answered), available=len(allowed),
                target=MIN_SAMPLE * len(SECTIONS), sections=sections)
