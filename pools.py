"""Pool metadata for the /practice scope chooser (computed server-side).

Owner corrections (2026-10-02, after the initial decorative build):
- SEEN stat replaces the decorative DIFFICULTY donut: distinct qids the
  current profile has practice events for (correct/incorrect/skipped
  all count as seen), scoped to the selected pool.
- EST. TIME = questions x 1.2 min (owner formula).
- Section progress bars = fraction of the section's bank qids actually
  seen by this profile (the spec's static values were wrong for real
  users; owner caught 1B showing 50% while data said 4/36).
"""
from analytics import SECTIONS, SECTION_NAMES

# Scope label shown as the preview title.
_POOL_LABELS = {
    "all": "All topics",
    "Law": "Law",
    "Ethics": "Ethics",
}
for _s in SECTIONS:
    _POOL_LABELS[_s] = SECTION_NAMES[_s]

# Sections included in each scope (drives INCLUDES + per-scope seen math).
_POOL_INCLUDES = {
    "all": ["1A", "1B", "1C", "2A", "2B", "2C"],
    "Law": ["1A", "1B", "1C"],
    "Ethics": ["2A", "2B", "2C"],
    "1A": ["1A"], "1B": ["1B"], "1C": ["1C"],
    "2A": ["2A"], "2B": ["2B"], "2C": ["2C"],
}


def est_time(n_questions):
    """Owner formula: 1.2 min per question, shown as a whole-minute '~N min'."""
    return "~%d min" % max(1, round(n_questions * 1.2))


def _seen_qids(conn, profile_id, bank_hash):
    """Distinct qids with ANY practice event for this profile (skips count)."""
    if profile_id is None:
        return set()
    return {r["qid"] for r in conn.execute(
        "SELECT DISTINCT qid FROM practice_events "
        "WHERE profile_id = ? AND bank_hash = ?",
        (profile_id, bank_hash)).fetchall()}


def pool_meta(conn, bank_hash, profile_id=None, allowed_qids=None):
    """All scopes with real counts + real seen data for this profile.

    Each scope: {id, label, sub, group, count, seen, progress, includes,
    includes_names, time}.
    """
    rows = conn.execute(
        "SELECT section, qid FROM question_bank WHERE bank_hash = ?",
        (bank_hash,)).fetchall()
    by_section = {}
    for r in rows:
        if allowed_qids is not None and r['qid'] not in allowed_qids:
            continue
        by_section.setdefault(r["section"], []).append(r["qid"])
    seen = _seen_qids(conn, profile_id, bank_hash)

    def scope_stats(sec_list):
        qids = [q for s in sec_list for q in by_section.get(s, [])]
        n = len(qids)
        seen_n = sum(1 for q in qids if q in seen)
        pct = round(100 * seen_n / n) if n else 0
        return n, seen_n, pct

    scopes = []

    def add(pid, group, sub=""):
        sec_list = _POOL_INCLUDES[pid]
        n, seen_n, pct = scope_stats(sec_list)
        scopes.append({
            "id": pid,
            "group": group,            # "pool" | "law" | "ethics"
            "label": _POOL_LABELS[pid],
            "sub": sub,
            "count": n,
            "seen": seen_n,
            "progress": pct,
            "includes": sec_list,
            "includes_names": [SECTION_NAMES[s] for s in sec_list],
            "time": est_time(n),
        })

    add("all", "pool", "Fixed free sample" if allowed_qids is not None else "The full verified bank")
    add("Law", "pool", "includes 1A, 1B, 1C")
    add("Ethics", "pool", "includes 2A, 2B, 2C")
    for s in ("1A", "1B", "1C"):
        add(s, "law")
    for s in ("2A", "2B", "2C"):
        add(s, "ethics")
    return scopes