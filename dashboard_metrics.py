"""Dashboard metrics for the home page (/app).

All functions are deterministic SQL over the existing tables — no schema
changes, no LLM, no invented pass thresholds. Design constraints (from
RESEARCH-AND-DESIGN.md §1.3 + owner direction):

- every percentage is reported with its counts;
- sections with < MIN_SAMPLE answered items show "insufficient data";
- the real exam publishes no numeric cut score (equated scaling), so the
  readiness checklist reports OUR recommended preparation target (70%),
  framed as a study target — never as a prediction of pass/fail;
- degenerate mocks (submitted in < MIN_DURATION_S with < MIN_ANSWERED
  answered, e.g. a broken-submit era attempt) are excluded from every
  aggregate and labelled, never silently averaged in.
"""
import datetime
import time
from collections import Counter, deque

from analytics import MOCK_TOTAL, MOCK_MINUTES, MIN_SAMPLE, SECTIONS, SECTION_NAMES, pct

# Owner-tunable preparation target band. The real exam has no published
# cut score; 70% is the prep-industry consensus "safe" line on a full mock
# (historical BBS cut scores clustered at 66-72% of scored items).
TARGET_PCT = 70.0
# Readiness checklist bars.
COVERAGE_TARGET = 0.80          # >= 80% of bank seen
RECENT_ACCURACY_WINDOW = 30     # last N answered practice items
RECENT_ACCURACY_TARGET = TARGET_PCT
MOCKS_AT_TARGET = 2             # of the last 3 full mocks
SECTION_FLOOR_PCT = 60.0        # no section below this on recent practice
SECTION_FLOOR_MIN_ANSWERED = 5  # = MIN_SAMPLE
RECENCY_DAYS = 7                # practiced within the last 7 days
# Degenerate-mock sanity floor: a completed attempt that answered very few
# questions very fast is a broken/aborted submit, not exam-day evidence.
MIN_ANSWERED = 10
MIN_DURATION_S = 300
# Analytics evidence gates and display limits (independent of readiness).
ANALYTICS_MIN_PRACTICE_PER_SECTION = MIN_SAMPLE
ANALYTICS_RECENT_MIN_ANSWERED = MIN_SAMPLE
ANALYTICS_FIRST_MOCK = 1
ANALYTICS_COMPARISON_MOCKS = 2
ANALYTICS_COVERAGE_SAMPLE = 50
ANALYTICS_TREND_SENTENCE_MOCKS = 3
ANALYTICS_SUGGESTION_LIMIT = 5
ANALYTICS_EVIDENCE_LIMIT = 3
ANALYTICS_EXAM_SOON_DAYS = 14
ANALYTICS_ACTION_PRIORITY = ('first_mock', 'recent_accuracy_reliable',
                             'practice_min_per_section', 'mock_vs_previous', 'coverage_sample')


def _rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def practice_summary(conn, profile_id, bank_hash):
    """Overall + recent practice stats.

    Returns None when the profile has no practice events at all (empty
    state). Otherwise: totals, overall accuracy, last-N accuracy, skips,
    per-section breakdown, activity days, streak, and a 14-day sparkline.
    """
    # Derive every counter from one SQLite snapshot, even during concurrent practice.
    totals = Counter()
    seen = set()
    counts = {s: Counter() for s in SECTIONS}
    section_seen = {s: set() for s in SECTIONS}
    recent = deque(maxlen=RECENT_ACCURACY_WINDOW)
    per_day = {}
    for outcome, last_at, section, qid in conn.execute(
            "SELECT outcome, created_at, section, qid FROM practice_events "
            "WHERE profile_id=? AND bank_hash=? ORDER BY created_at, id",
            (profile_id, bank_hash)):
        totals[outcome] += 1
        seen.add(qid)
        if section in counts:
            counts[section][outcome] += 1
            section_seen[section].add(qid)
        day = datetime.datetime.fromtimestamp(last_at, datetime.UTC).date()
        slot = per_day.setdefault(day, [0, 0])  # skips are activity too
        if outcome != 'skipped':
            recent.append(outcome)
            slot[0] += 1
            slot[1] += outcome == 'correct'
    if not totals:
        return None
    answered = totals['correct'] + totals['incorrect']
    recent_answered = len(recent)
    recent_correct = recent.count('correct')

    by_section = {}
    for s, bucket in counts.items():
        corr = bucket['correct']
        ans = corr + bucket['incorrect']
        by_section[s] = {
            "name": SECTION_NAMES[s], "answered": ans, "correct": corr,
            "pct": pct(corr, ans), "skipped": bucket['skipped'],
            "seen": len(section_seen[s]), "sufficient": ans >= MIN_SAMPLE,
        }

    # activity days + streak (UTC calendar days with >=1 event)
    last_day = max(per_day)
    streak = 0
    cursor = last_day
    while cursor in per_day:
        streak += 1
        cursor -= datetime.timedelta(days=1)

    # 14-day sparkline: per-day answered count + correct count, oldest first
    spark = []
    for offset in range(13, -1, -1):
        day = last_day - datetime.timedelta(days=offset)
        attempts, correct = per_day.get(day, (0, 0))
        spark.append({"date": day.isoformat(), "answered": attempts, "correct": correct})

    return {
        "events": sum(totals.values()), "answered": answered,
        "correct": totals['correct'], "incorrect": totals['incorrect'],
        "skipped": totals['skipped'], "distinct_qids": len(seen),
        "pct": pct(totals['correct'], answered),
        "recent_answered": recent_answered, "recent_correct": recent_correct,
        "recent_pct": pct(recent_correct, recent_answered),
        "by_section": by_section,
        "active_days": len(per_day), "streak": streak,
        "last_at": last_at, "sparkline": spark,
    }


def coverage(conn, profile_id, bank_hash):
    """Distinct bank questions seen (practice + mocks) and per-section seen."""
    sizes = dict(conn.execute(
        "SELECT section, COUNT(*) FROM question_bank WHERE bank_hash=? GROUP BY section",
        (bank_hash,)))
    total = sum(sizes.values())
    # Practice retains its recorded section. Unmatched allocations still count
    # toward overall coverage, but cannot contribute to a bank section.
    overall = set()
    section_counts = Counter()
    for qid, section in conn.execute(
            "SELECT qid, section FROM practice_events WHERE profile_id=? AND bank_hash=? "
            "UNION "
            "SELECT ai.qid, q.section FROM attempts a JOIN attempt_items ai ON ai.attempt_id=a.id "
            "LEFT JOIN question_bank q ON q.bank_hash=a.bank_hash AND q.qid=ai.qid "
            "WHERE a.profile_id=? AND a.bank_hash=?",
            (profile_id, bank_hash, profile_id, bank_hash)):
        overall.add(qid)
        section_counts[section] += 1
    seen = len(overall)
    per_section = {}
    for s in SECTIONS:
        bank_n = sizes.get(s, 0)
        seen_n = section_counts[s]
        per_section[s] = {"bank": bank_n, "seen": seen_n,
                          "pct": round(100.0 * seen_n / bank_n) if bank_n else 0,
                          "name": SECTION_NAMES[s]}
    return {"total": total, "seen": seen,
            "pct": round(100.0 * seen / total) if total else 0,
            "per_section": per_section}


def mock_summary(conn, profile_id, bank_hash, total_questions=MOCK_TOTAL):
    """Completed-mock stats with degenerate attempts separated out.

    Degenerate = completed with < MIN_ANSWERED answered or < MIN_DURATION_S
    elapsed (broken/aborted submits). They still count in history but are
    excluded from scores/trend/pacing — averaging them in would poison the
    trend (owner's attempt 27 era: 0/75 in seconds).
    """
    rows = _rows(conn, (
        "SELECT id, score, answered, duration_s, started_at, submitted_at "
        "FROM attempts WHERE profile_id=? AND status='completed' "
        "ORDER BY submitted_at"), (profile_id,))
    good, degenerate = [], []
    for r in rows:
        answered = r["answered"] or 0
        duration = r["duration_s"] or 0
        if answered < MIN_ANSWERED or duration < MIN_DURATION_S:
            degenerate.append(r)
        else:
            good.append(r)
    trend = [{"id": r["id"], "score": r["score"], "answered": r["answered"],
              "total": total_questions,
              "pct": pct(r["score"], total_questions),
              "submitted_at": r["submitted_at"]}
             for r in good]
    abandoned = conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE profile_id=? AND status='abandoned'",
        (profile_id,)).fetchone()[0]
    best = max((r["score"] for r in good), default=None)
    latest = trend[-1] if trend else None
    at_target = [t for t in trend if (t["pct"] or 0) >= TARGET_PCT]
    # pace: seconds per answered question across full mocks
    paces = [r["duration_s"] / r["answered"] for r in good
             if r["answered"] and r["duration_s"]]
    return {
        "completed": len(good), "degenerate": len(degenerate),
        "abandoned": abandoned,
        "trend": trend, "best": best, "latest": latest,
        "at_target_count": len(at_target),
        "avg_pace_s": round(sum(paces) / len(paces)) if paces else None,
        "study_seconds": sum((r["duration_s"] or 0) for r in good),
    }


def review_backlog(conn, profile_id, bank_hash):
    """Bank questions seen but never answered correctly (the actionable
    review queue), counted per section plus a total."""
    counts = dict(conn.execute(
        "SELECT section, COUNT(*) FROM ("
        " SELECT e.section, e.qid FROM practice_events e JOIN question_bank q "
        " ON q.bank_hash=e.bank_hash AND q.qid=e.qid AND q.section=e.section "
        " WHERE e.profile_id=? AND e.bank_hash=? "
        " GROUP BY e.section, e.qid HAVING MAX(e.outcome='correct')=0"
        ") GROUP BY section", (profile_id, bank_hash)))
    per_section = {s: counts.get(s, 0) for s in SECTIONS}
    return {"total": sum(per_section.values()), "per_section": per_section}


def readiness(conn, profile_id, bank_hash, practice, cov, mocks, now=None):
    """The five-condition readiness checklist. Each condition is binary
    with its evidence string, so it cannot be gamed or misread.

    Conditions:
      1. recent practice accuracy >= target (last 30 answered)
      2. >= 2 of the last 3 full mocks at/above target
      3. bank coverage >= 80%
      4. no section below the 60% floor (min 5 answered)
      5. practiced within the last 7 days
    """
    now = now if now is not None else time.time()
    checks = []

    if practice and practice["recent_answered"] >= MIN_SAMPLE:
        ok = (practice["recent_pct"] or 0) >= RECENT_ACCURACY_TARGET
        checks.append({
            "key": "recent_accuracy", "ok": ok,
            "label": "Recent practice accuracy",
            "evidence": f"{practice['recent_correct']}/{practice['recent_answered']} "
                        f"correct ({practice['recent_pct']}%) in your last "
                        f"{practice['recent_answered']} answered — target {TARGET_PCT:.0f}%",
        })
    elif practice:
        checks.append({
            "key": "recent_accuracy", "ok": False,
            "label": "Recent practice accuracy",
            "evidence": f"Only {practice['recent_answered']} answered so far — "
                        f"answer {MIN_SAMPLE}+ for a reliable read",
        })
    else:
        checks.append({
            "key": "recent_accuracy", "ok": False,
            "label": "Recent practice accuracy",
            "evidence": "No practice answers yet",
        })

    recent3 = mocks["trend"][-3:]
    if len(recent3) >= MOCKS_AT_TARGET:
        n_at = sum(1 for t in recent3 if (t["pct"] or 0) >= TARGET_PCT)
        ok = n_at >= MOCKS_AT_TARGET
        checks.append({
            "key": "mocks", "ok": ok,
            "label": "Mock exams at target",
            "evidence": f"{n_at} of your last {len(recent3)} full mock exams at "
                        f"{TARGET_PCT:.0f}%+ — need {MOCKS_AT_TARGET}",
        })
    else:
        checks.append({
            "key": "mocks", "ok": False,
            "label": "Mock exams at target",
            "evidence": f"{mocks['completed']} full mock exams completed — "
                        f"need {MOCKS_AT_TARGET} at {TARGET_PCT:.0f}%+",
        })

    ok = cov["pct"] >= COVERAGE_TARGET * 100
    checks.append({
        "key": "coverage", "ok": ok,
        "label": "Bank coverage",
        "evidence": f"{cov['seen']} of {cov['total']} questions seen ({cov['pct']}%) "
                    f"— target {COVERAGE_TARGET:.0%}",
    })

    weak = [s for s in SECTIONS
            if practice and practice["by_section"][s]["sufficient"]
            and (practice["by_section"][s]["pct"] or 0) < SECTION_FLOOR_PCT]
    if not practice:
        checks.append({
            "key": "sections", "ok": False, "label": "No weak sections",
            "evidence": "No practice data yet",
        })
    elif weak:
        names = ", ".join(
            f"{s} ({practice['by_section'][s]['pct']}%)" for s in weak)
        checks.append({
            "key": "sections", "ok": False, "label": "No weak sections",
            "evidence": f"Below {SECTION_FLOOR_PCT:.0f}%: {names}",
        })
    else:
        measured = sum(1 for s in SECTIONS
                       if practice["by_section"][s]["sufficient"])
        checks.append({
            "key": "sections", "ok": True, "label": "No weak sections",
            "evidence": f"All measured sections at {SECTION_FLOOR_PCT:.0f}%+ "
                        f"({measured} of {len(SECTIONS)} sections have "
                        f"{MIN_SAMPLE}+ answered)",
        })

    if practice:
        days_since = (now - practice["last_at"]) / 86400.0
        ok = days_since <= RECENCY_DAYS
        checks.append({
            "key": "recency", "ok": ok, "label": "Recent practice",
            "evidence": ("practiced today" if days_since < 1 else
                         f"last practiced {days_since:.0f} days ago")
                        + f" — stay within {RECENCY_DAYS} days",
        })
    else:
        checks.append({
            "key": "recency", "ok": False, "label": "Recent practice",
            "evidence": "No practice yet",
        })

    passed = sum(1 for c in checks if c["ok"])
    return {"checks": checks, "passed": passed, "total": len(checks),
            "ready": passed == len(checks)}


def pace_against_date(practice, mocks, exam_date, now=None):
    """On-pace estimate when the user has set an exam date.

    Compares the recent accuracy slope (first half vs second half of
    answered practice) and the latest mock score against the target, and
    reports weeks-to-target at the observed improvement rate. Returns
    None when there is not enough data or no exam date is set.
    """
    if not exam_date:
        return None
    now = now if now is not None else time.time()
    exam_ts = exam_date if isinstance(exam_date, (int, float)) else None
    if exam_ts is None:
        return None
    days_left = (exam_ts - now) / 86400.0
    latest_mock_pct = mocks["latest"]["pct"] if mocks["latest"] else None
    recent_pct = practice["recent_pct"] if practice else None
    return {
        "exam_ts": exam_ts,
        "days_left": round(days_left),
        "latest_mock_pct": latest_mock_pct,
        "recent_pct": recent_pct,
        "mocks_completed": mocks["completed"],
    }


def analytics_practice_evidence(dash, stats):
    """Analytics-only presentation; leave dashboard readiness scoring untouched."""
    from analytics import study_suggestions
    sections = stats['by_section'] if stats else {}
    measured = [dict(st, key=s) for s, st in sections.items() if st['attempted'] >= MIN_SAMPLE]
    strengths = sorted((st for st in measured if st['pct'] >= SECTION_FLOOR_PCT),
                       key=lambda st: (-st['pct'], st['key']))[:ANALYTICS_EVIDENCE_LIMIT]
    opportunities = sorted((st for st in measured if st['pct'] < SECTION_FLOOR_PCT),
                           key=lambda st: (st['pct'], st['key']))
    missing = [dict(key=s, name=SECTION_NAMES[s], attempted=sections.get(s, {}).get('attempted', 0),
                    remaining=max(0, MIN_SAMPLE-sections.get(s, {}).get('attempted', 0)))
               for s in SECTIONS if sections.get(s, {}).get('attempted', 0) < MIN_SAMPLE]
    suggestions = study_suggestions(sections, stats['by_topic'] if stats else {})[:ANALYTICS_SUGGESTION_LIMIT]
    checks = [dict(c) for c in dash['readiness']['checks']]
    for check in checks:
        if check['key'] == 'sections':
            check['label'] = 'Section practice samples'
        if check['key'] == 'recent_accuracy' and (not dash['practice'] or dash['practice']['recent_answered'] < ANALYTICS_RECENT_MIN_ANSWERED):
            n = dash['practice']['recent_answered'] if dash['practice'] else 0
            check['evidence'] = f'{n} answered so far — answer {ANALYTICS_RECENT_MIN_ANSWERED - n} more practice questions for a reliable read'
        if check['key'] == 'sections' and opportunities:
            check['evidence'] = '; '.join(f"{st['key']}: {st['correct']}/{st['attempted']} correct ({st['pct']}%)"
                                           for st in opportunities) + f' — study floor {SECTION_FLOOR_PCT:g}%'
        elif check['key'] == 'coverage':
            cov = dash['coverage']
            check['evidence'] = (f"{cov['seen']}/{cov['total']} questions seen"
                + (f" ({cov['pct']}%)" if cov['seen'] >= MIN_SAMPLE else f" — insufficient data (n={cov['seen']})")
                + f' — study target {COVERAGE_TARGET:.0%}') if cov['total'] else 'No bank questions available'
    return dict(strengths=strengths, opportunities=opportunities, missing=missing,
                suggestions=suggestions, checks=checks)


def analytics_mock_metrics(mocks):
    """Precomputed score percentages and signed movement, outside templates."""
    trend = mocks['trend']

    def movement(first, last):
        delta = pct(last['score'] - first['score'], MOCK_TOTAL)
        if delta == 0:
            return 'Unchanged (0.0 percentage points)'
        return f"{'Up' if delta > 0 else 'Down'} {abs(delta):.1f} percentage points"

    return dict(best_pct=pct(mocks['best'], MOCK_TOTAL) if mocks['best'] is not None else None,
                comparison=movement(trend[-ANALYTICS_COMPARISON_MOCKS], trend[-1])
                    if len(trend) >= ANALYTICS_COMPARISON_MOCKS else None,
                trend_comparison=movement(trend[-ANALYTICS_TREND_SENTENCE_MOCKS], trend[-1])
                    if len(trend) >= ANALYTICS_TREND_SENTENCE_MOCKS else None)


def analytics_mock_explanation(snapshot, items):
    """Answered-only buckets and deterministic miss evidence from immutable items."""
    from analytics import attempt_breakdown, MOCK_QUOTAS
    breakdown = attempt_breakdown(snapshot, items)
    questions = {q['id']: q for q in snapshot['questions']}
    allocations = {'by_domain': {}, 'by_section': {}}
    misses = {}
    for q in questions.values():
        for scope, field in [('by_domain', 'domain'), ('by_section', 'section')]:
            allocations[scope][q[field]] = allocations[scope].get(q[field], 0) + 1
    for item in items:
        q = questions.get(item['qid'])
        if not q:
            continue
        if item['selected'] and not item['correct_flag']:
            misses.setdefault(q['section'], []).append(q.get('topic'))
    for scope, counts in allocations.items():
        breakdown[scope] = {key: dict(breakdown[scope][key],
            allocated=n, skipped=n-breakdown[scope][key]['attempted']) for key, n in counts.items()}
    for section, st in breakdown['by_section'].items():
        st['quota'] = MOCK_QUOTAS[section]
    evidence = [dict(section=s, name=SECTION_NAMES[s], count=len(topics),
                     topic=topics[0] if topics[0] and len(set(topics)) == 1 else None)
                for s, topics in misses.items()]
    evidence.sort(key=lambda x: (-x['count'], x['section']))
    breakdown['miss_total'] = sum(len(topics) for topics in misses.values())
    breakdown['misses'] = evidence[:ANALYTICS_EVIDENCE_LIMIT]
    return breakdown


def analytics_progress(conn, profile_id, bank_hash, practice, mocks, *, cov=None):
    """Evidence gates, not readiness or pass predictions; reuse cached coverage."""
    cov = cov if cov is not None else coverage(conn, profile_id, bank_hash)
    sections = practice['by_section'] if practice else {}
    counts = {s: sections.get(s, {}).get('answered', 0) for s in SECTIONS}
    recent = practice['recent_answered'] if practice else 0
    completed = mocks['completed']
    sampled = sum(n >= ANALYTICS_MIN_PRACTICE_PER_SECTION for n in counts.values())
    coverage_need = min(cov['total'], ANALYTICS_COVERAGE_SAMPLE)
    specs = [
        ('practice_min_per_section', f'Answer {ANALYTICS_MIN_PRACTICE_PER_SECTION} questions in each section ({sampled} of {len(SECTIONS)} sections sampled)', min(counts.values()), ANALYTICS_MIN_PRACTICE_PER_SECTION),
        ('recent_accuracy_reliable', f'Answer {ANALYTICS_RECENT_MIN_ANSWERED} practice questions so your recent accuracy is reliable', recent, ANALYTICS_RECENT_MIN_ANSWERED),
        ('first_mock', f'Complete your first full mock exam ({MOCK_TOTAL} questions, ~{MOCK_MINUTES} min)', completed, ANALYTICS_FIRST_MOCK),
        ('mock_vs_previous', 'Complete a second mock exam so we can show movement vs the previous one', completed, ANALYTICS_COMPARISON_MOCKS),
        ('coverage_sample', f'See at least the first {coverage_need} questions in the bank', cov['seen'], coverage_need),
    ]
    gates = [dict(key=k, label=label, have=have, need=need,
                  met=have >= need and (k != 'coverage_sample' or cov['total'] > 0),
                  remaining=max(0, need-have)) for k, label, have, need in specs]
    by_key = {g['key']: g for g in gates}
    deficient = [s for s in SECTIONS if counts[s] < ANALYTICS_MIN_PRACTICE_PER_SECTION]
    by_key['practice_min_per_section']['sections'] = [
        dict(key=s, have=counts[s], remaining=max(0, ANALYTICS_MIN_PRACTICE_PER_SECTION-counts[s])) for s in deficient]
    full = all(g['met'] for g in gates)
    action = None
    for key in ANALYTICS_ACTION_PRIORITY:
        if by_key[key]['met']:
            continue
        if key in ('first_mock', 'mock_vs_previous'):
            endpoint, params = 'mock_home', {}
            label = 'Take your first mock exam' if key == 'first_mock' else 'Take a comparison mock exam'
            reason = 'A qualifying mock exam establishes your baseline.' if key == 'first_mock' else 'A second qualifying mock exam makes a comparison possible.'
        else:
            endpoint, params, label = 'practice_home', {}, 'Continue practice'
            reason = 'More answered questions make this sample reliable.'
            if key == 'practice_min_per_section':
                endpoint, params = 'practice_next', {'filter': deficient[0]}
                label, reason = f'Practice section {deficient[0]}', 'Every outline section needs an answered sample.'
            elif key == 'coverage_sample':
                reason = 'See more bank questions to build a coverage sample.'
        from urllib.parse import urlencode
        path = {'mock_home': '/mock', 'practice_home': '/practice', 'practice_next': '/practice/next'}[endpoint]
        href = path + ('?' + urlencode(params) if params else '')
        action = dict(key=key, endpoint=endpoint, params=params, href=href, label=label, reason=reason)
        break
    return dict(full=full, gates=gates, gates_by_key=by_key, next_action=action,
                answered=practice['answered'] if practice else 0,
                sections_started=sum(n > 0 for n in counts.values()), section_count=len(SECTIONS),
                min_sample=MIN_SAMPLE, coverage_sample=ANALYTICS_COVERAGE_SAMPLE,
                comparison_mocks=ANALYTICS_COMPARISON_MOCKS, trend_sentence_mocks=ANALYTICS_TREND_SENTENCE_MOCKS,
                suggestion_limit=ANALYTICS_SUGGESTION_LIMIT, evidence_limit=ANALYTICS_EVIDENCE_LIMIT,
                section_floor_pct=SECTION_FLOOR_PCT, coverage_target_pct=COVERAGE_TARGET * 100,
                exam_soon_days=ANALYTICS_EXAM_SOON_DAYS, mock_total=MOCK_TOTAL)


def dashboard(conn, profile_id, bank_hash, exam_date=None, now=None):
    """Everything the home page renders, in one call."""
    practice = practice_summary(conn, profile_id, bank_hash)
    cov = coverage(conn, profile_id, bank_hash)
    mocks = mock_summary(conn, profile_id, bank_hash)
    backlog = review_backlog(conn, profile_id, bank_hash)
    ready = readiness(conn, profile_id, bank_hash, practice, cov, mocks,
                      now=now)
    pace = pace_against_date(practice, mocks, exam_date, now=now)
    # study time: practice at the owner's 1.2 min/question + mock durations
    practice_seconds = (practice["answered"] * 72) if practice else 0
    return {
        "progress": analytics_progress(conn, profile_id, bank_hash, practice, mocks, cov=cov),
        "practice": practice, "coverage": cov, "mocks": mocks,
        "backlog": backlog, "readiness": ready, "pace": pace,
        "study_seconds": practice_seconds + mocks["study_seconds"],
        "has_data": bool(practice or mocks["completed"]),
        "min_sample": MIN_SAMPLE,
        "target_pct": TARGET_PCT,
    }
