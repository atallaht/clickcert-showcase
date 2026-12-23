"""Immutable single-program question revisions and bank membership.

Canonical content is UTF-8 JSON, sorted keys, compact separators. Only the
explicit substantive fields below define a revision; provenance/bookkeeping is
stored separately on immutable bank membership. Historical rows are not rewritten.
"""
import hashlib
import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS question_revisions (
 id INTEGER PRIMARY KEY, qid TEXT NOT NULL, version INTEGER NOT NULL,
 fingerprint TEXT NOT NULL, snapshot_json TEXT NOT NULL,
 parent_id INTEGER REFERENCES question_revisions(id), created_at REAL NOT NULL,
 UNIQUE(qid,version), UNIQUE(qid,fingerprint)
);
CREATE TABLE IF NOT EXISTS bank_memberships (
 bank_hash TEXT NOT NULL REFERENCES bank_imports(bank_hash), qid TEXT NOT NULL,
 revision_id INTEGER NOT NULL REFERENCES question_revisions(id),
 PRIMARY KEY(bank_hash,qid)
);
CREATE TABLE IF NOT EXISTS active_bank (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 bank_hash TEXT REFERENCES bank_imports(bank_hash)
);
CREATE TABLE IF NOT EXISTS bank_membership_metadata (
 bank_hash TEXT NOT NULL, qid TEXT NOT NULL, metadata_json TEXT NOT NULL,
 PRIMARY KEY(bank_hash,qid),
 FOREIGN KEY(bank_hash,qid) REFERENCES bank_memberships(bank_hash,qid)
);
CREATE TRIGGER IF NOT EXISTS immutable_membership_metadata_update BEFORE UPDATE ON bank_membership_metadata
BEGIN SELECT RAISE(ABORT,'immutable membership metadata'); END;
CREATE TRIGGER IF NOT EXISTS immutable_membership_metadata_delete BEFORE DELETE ON bank_membership_metadata
BEGIN SELECT RAISE(ABORT,'immutable membership metadata'); END;
CREATE TABLE IF NOT EXISTS bank_publications (
 id INTEGER PRIMARY KEY, bank_hash TEXT NOT NULL REFERENCES bank_imports(bank_hash),
 published_at REAL NOT NULL, provenance TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_publication_update BEFORE UPDATE ON bank_publications
BEGIN SELECT RAISE(ABORT,'immutable publication'); END;
CREATE TRIGGER IF NOT EXISTS immutable_publication_delete BEFORE DELETE ON bank_publications
BEGIN SELECT RAISE(ABORT,'immutable publication'); END;
CREATE TABLE IF NOT EXISTS revision_reviews (
 revision_id INTEGER PRIMARY KEY REFERENCES question_revisions(id),
 status TEXT NOT NULL DEFAULT 'unreviewed' CHECK(status IN ('unreviewed','investigating','needs_revision','published_monitoring','closed')),
 evidence TEXT NOT NULL DEFAULT '', requested_fixes TEXT NOT NULL DEFAULT '',
 acceptance_criteria TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback_exports (
 id TEXT PRIMARY KEY, revision_id INTEGER NOT NULL REFERENCES question_revisions(id),
 exported_at REAL NOT NULL, base_fingerprint TEXT NOT NULL,
 packet_json TEXT NOT NULL, markdown TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_export_update BEFORE UPDATE ON feedback_exports
BEGIN SELECT RAISE(ABORT,'immutable export'); END;
CREATE TRIGGER IF NOT EXISTS immutable_export_delete BEFORE DELETE ON feedback_exports
BEGIN SELECT RAISE(ABORT,'immutable export'); END;
CREATE TABLE IF NOT EXISTS review_history (
 id INTEGER PRIMARY KEY, revision_id INTEGER NOT NULL REFERENCES question_revisions(id),
 saved_at REAL NOT NULL, assessment_json TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_review_history_update BEFORE UPDATE ON review_history
BEGIN SELECT RAISE(ABORT,'immutable review history'); END;
CREATE TRIGGER IF NOT EXISTS immutable_review_history_delete BEFORE DELETE ON review_history
BEGIN SELECT RAISE(ABORT,'immutable review history'); END;
CREATE TABLE IF NOT EXISTS question_feedback (
 id TEXT PRIMARY KEY, profile_id INTEGER NOT NULL REFERENCES profiles(id),
 revision_id INTEGER NOT NULL REFERENCES question_revisions(id),
 vote TEXT NOT NULL CHECK(vote IN ('up','down')),
 reason TEXT CHECK(reason IN ('factual','unrelated','confusing')),
 comment TEXT NOT NULL DEFAULT '' CHECK(length(comment)<=2000),
 created_at REAL NOT NULL, updated_at REAL NOT NULL,
 UNIQUE(profile_id,revision_id),
 CHECK((vote='up' AND reason IS NULL AND comment='') OR (vote='down' AND reason IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_feedback_revision ON question_feedback(revision_id,updated_at);
CREATE TRIGGER IF NOT EXISTS immutable_bank_content_update BEFORE UPDATE ON question_bank
BEGIN SELECT RAISE(ABORT,'immutable bank content'); END;
CREATE TRIGGER IF NOT EXISTS immutable_bank_content_delete BEFORE DELETE ON question_bank
BEGIN SELECT RAISE(ABORT,'immutable bank content'); END;
CREATE TRIGGER IF NOT EXISTS immutable_bank_import_update BEFORE UPDATE ON bank_imports
BEGIN SELECT RAISE(ABORT,'immutable bank import'); END;
CREATE TRIGGER IF NOT EXISTS immutable_bank_import_delete BEFORE DELETE ON bank_imports
BEGIN SELECT RAISE(ABORT,'immutable bank import'); END;
CREATE TRIGGER IF NOT EXISTS immutable_revision_update BEFORE UPDATE ON question_revisions
BEGIN SELECT RAISE(ABORT,'immutable revision'); END;
CREATE TRIGGER IF NOT EXISTS immutable_revision_delete BEFORE DELETE ON question_revisions
BEGIN SELECT RAISE(ABORT,'immutable revision'); END;
CREATE TRIGGER IF NOT EXISTS immutable_membership_update BEFORE UPDATE ON bank_memberships
BEGIN SELECT RAISE(ABORT,'immutable membership'); END;
CREATE TRIGGER IF NOT EXISTS immutable_membership_delete BEFORE DELETE ON bank_memberships
BEGIN SELECT RAISE(ABORT,'immutable membership'); END;
"""


CONTENT_FIELDS = frozenset((
    'id', 'stem', 'options', 'correct', 'rationale', 'source_reference',
    'domain', 'section', 'task', 'topic', 'difficulty', 'integrated_vignette',
    'primary_domain', 'verification_excerpt', 'rationale_best', 'rationale_others',
    'excerpt', 'sources', 'excerpt_source',
))


def canonical(item):
    content = {k: v for k, v in item.items() if k in CONTENT_FIELDS}
    content['task'] = item.get('task') or ''
    return json.dumps(content,
                      sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def fingerprint(item):
    return hashlib.sha256(canonical(item).encode('utf-8')).hexdigest()


def row_snapshot(row):
    return dict(id=row['qid'], stem=row['stem'], options=json.loads(row['options_json']),
                correct=row['correct'], rationale=row['rationale'],
                source_reference=row['source_reference'], domain=row['domain'],
                section=row['section'], topic=row['topic'], task=row['task'] or '')


def add_memberships(conn, bh, items, created_at):
    for item in items:
        item = dict(item, task=item.get('task') or '')
        fp = fingerprint(item)
        revision = conn.execute('SELECT id FROM question_revisions WHERE qid=? AND fingerprint=?',
                                (item['id'], fp)).fetchone()
        if not revision:
            # Preserve immutable pre-policy fingerprint records and their votes.
            revision = next((r for r in conn.execute('SELECT id,snapshot_json FROM question_revisions WHERE qid=? ORDER BY version', (item['id'],))
                             if canonical(json.loads(r['snapshot_json'])) == canonical(item)), None)
        if revision:
            rid = revision['id']
        else:
            previous = conn.execute('SELECT id,version FROM question_revisions WHERE qid=? ORDER BY version DESC LIMIT 1',
                                    (item['id'],)).fetchone()
            rid = conn.execute('INSERT INTO question_revisions(qid,version,fingerprint,snapshot_json,parent_id,created_at) VALUES(?,?,?,?,?,?)',
                               (item['id'], previous['version'] + 1 if previous else 1,
                                fp, canonical(item), previous['id'] if previous else None,
                                created_at)).lastrowid
        conn.execute('INSERT OR IGNORE INTO bank_memberships(bank_hash,qid,revision_id) VALUES(?,?,?)',
                     (bh, item['id'], rid))
        conn.execute('INSERT OR IGNORE INTO bank_membership_metadata(bank_hash,qid,metadata_json) VALUES(?,?,?)',
                     (bh, item['id'], json.dumps({k:v for k,v in item.items() if k not in CONTENT_FIELDS}, sort_keys=True, ensure_ascii=False)))


REVIEW_STATUSES = ('unreviewed','investigating','needs_revision','published_monitoring','closed')
REASONS = {'factual':'Factually incorrect','unrelated':'Unrelated','confusing':'Confusing'}


def current_rows(conn, bh):
    rows = conn.execute("""SELECT m.qid,r.id AS revision_id,r.version,r.snapshot_json,
      COALESCE(v.status,'unreviewed') AS review_status,
      COUNT(f.id) AS voters, COALESCE(SUM(f.vote='up'),0) AS helpful,
      COALESCE(SUM(f.vote='down'),0) AS unhelpful,
      COALESCE(SUM(f.reason='factual'),0) AS factual,
      COALESCE(SUM(f.reason='unrelated'),0) AS unrelated,
      COALESCE(SUM(f.reason='confusing'),0) AS confusing,
      MAX(CASE WHEN f.vote='down' THEN f.updated_at END) AS latest
      FROM bank_memberships m JOIN question_revisions r ON r.id=m.revision_id
      LEFT JOIN revision_reviews v ON v.revision_id=r.id
      LEFT JOIN question_feedback f ON f.revision_id=r.id
      WHERE m.bank_hash=? GROUP BY m.qid,r.id""", (bh,)).fetchall()
    import analytics
    return [{**json.loads(row['snapshot_json']), **dict(row),
             'negative_rate':analytics.pct(row['unhelpful'],row['voters']) if row['voters'] >= analytics.MIN_SAMPLE else None} for row in rows]


def table_page(conn, bh, args):
    rows = current_rows(conn,bh)
    search = args.get('search','').strip().casefold()[:200]
    rows = [r for r in rows if not search or search in (r['qid']+' '+r['stem']+' '+r['topic']).casefold()]
    for key in ('section','review_status'):
        if args.get(key):
            rows = [r for r in rows if r[key] == args[key]]
    reason = args.get('reason')
    if reason in REASONS:
        rows = [r for r in rows if r[reason] > 0]
    sort = args.get('sort','factual')
    if sort not in ('qid','helpful','unhelpful','voters','latest','review_status','topic','factual','negative_rate'):
        sort = 'factual'
    direction = args.get('direction','desc' if sort in ('factual','negative_rate') else 'asc')
    direction = 'desc' if direction == 'desc' else 'asc'
    if sort == 'negative_rate':
        sufficient = [r for r in rows if r['negative_rate'] is not None]
        insufficient = [r for r in rows if r['negative_rate'] is None]
        sufficient.sort(key=lambda r:(r['negative_rate'],r['qid']), reverse=direction == 'desc')
        rows = sufficient + sorted(insufficient,key=lambda r:r['qid'])
    else:
        rows.sort(key=lambda r:(r[sort] or 0, r['qid']) if sort == 'latest' else (r[sort],r['qid']), reverse=direction == 'desc')
    def number(name, default):
        try:
            return int(args.get(name,default))
        except (ValueError,TypeError):
            return default
    per_page = number('per_page',25)
    if per_page not in (10,25,50,100):
        per_page = 25
    total = len(rows)
    pages = max(1,(total+per_page-1)//per_page)
    page = min(pages,max(1,number('page',1)))
    return dict(rows=rows[(page-1)*per_page:page*per_page], total=total, page=page, pages=pages, per_page=per_page, sort=sort, direction=direction)


def revision_detail(conn, qid, rid=None, reason=None):
    revisions = [dict(r) for r in conn.execute('SELECT * FROM question_revisions WHERE qid=? ORDER BY version DESC',(qid,))]
    if not revisions:
        raise LookupError()
    active = conn.execute('SELECT m.revision_id FROM bank_memberships m JOIN active_bank a ON a.bank_hash=m.bank_hash WHERE m.qid=?',(qid,)).fetchone()
    current_id = active[0] if active else None
    selected = next((r for r in revisions if r['id'] == (rid or current_id or revisions[0]['id'])),None)
    if not selected:
        raise LookupError()
    reports = [dict(r) for r in conn.execute('SELECT id,vote,reason,comment,created_at,updated_at FROM question_feedback WHERE revision_id=? ORDER BY updated_at DESC,id',(selected['id'],))]
    review = conn.execute('SELECT * FROM revision_reviews WHERE revision_id=?',(selected['id'],)).fetchone()
    history = [dict(r, assessment=json.loads(r['assessment_json'])) for r in conn.execute('SELECT * FROM review_history WHERE revision_id=? ORDER BY saved_at DESC,id DESC',(selected['id'],))]
    return dict(revisions=revisions, selected=selected, current_id=current_id,
                q=json.loads(selected['snapshot_json']), reports=[r for r in reports if reason not in REASONS or r['reason']==reason],
                ratings=rating_counts(reports), review=dict(review) if review else dict(status='unreviewed',evidence='',requested_fixes='',acceptance_criteria=''),
                history=history, exports=conn.execute('SELECT id,exported_at,base_fingerprint FROM feedback_exports WHERE revision_id=? ORDER BY exported_at DESC',(selected['id'],)).fetchall())


def rating_counts(reports):
    import analytics
    n = len(reports)
    helpful = sum(r['vote']=='up' for r in reports)
    return dict(voters=n,helpful=helpful,unhelpful=n-helpful,
                negative_rate=analytics.pct(n-helpful,n) if n>=analytics.MIN_SAMPLE else None,
                reasons={k:sum(r['reason']==k for r in reports) for k in REASONS})


def save_review(conn, qid, rid, values):
    if not conn.execute('SELECT 1 FROM question_revisions WHERE qid=? AND id=?',(qid,rid)).fetchone():
        raise LookupError()
    assessment = {k:values.get(k,'').strip() for k in ('status','evidence','requested_fixes','acceptance_criteria')}
    if assessment['status'] not in REVIEW_STATUSES or any(len(v)>10000 for v in assessment.values()):
        raise ValueError()
    import time
    now = time.time()
    with conn:
        conn.execute('INSERT INTO revision_reviews(revision_id,status,evidence,requested_fixes,acceptance_criteria,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(revision_id) DO UPDATE SET status=excluded.status,evidence=excluded.evidence,requested_fixes=excluded.requested_fixes,acceptance_criteria=excluded.acceptance_criteria,updated_at=excluded.updated_at',
                     (rid,assessment['status'],assessment['evidence'],assessment['requested_fixes'],assessment['acceptance_criteria'],now))
        conn.execute('INSERT INTO review_history(revision_id,saved_at,assessment_json) VALUES(?,?,?)',(rid,now,json.dumps(assessment,sort_keys=True)))


def utc_stamp(value):
    import datetime
    return datetime.datetime.fromtimestamp(value,datetime.timezone.utc).isoformat(timespec='seconds')


def compare_revisions(conn, qid, left_id, right_id):
    import difflib
    details = [revision_detail(conn,qid,rid) for rid in (left_id,right_id)]
    now = time.time()
    starts = [conn.execute('SELECT MIN(p.published_at) FROM bank_publications p JOIN bank_memberships m ON m.bank_hash=p.bank_hash WHERE m.revision_id=?',(d['selected']['id'],)).fetchone()[0] for d in details]
    duration = min([30*86400]+[max(0,now-start) for start in starts]) if all(s is not None for s in starts) else None
    observations = []
    for detail,start in zip(details,starts):
        end = start+duration if duration is not None else None
        reports = detail['reports']
        window_reports = [r for r in reports if start <= r['updated_at'] <= end] if end is not None else []
        observations.append(dict(version=detail['selected']['version'],
                                 all_time=detail['ratings'],window=rating_counts(window_reports),
                                 start=utc_stamp(start) if start is not None else None,
                                 end=utc_stamp(end) if end is not None else None,
                                 available_days=round((now-start)/86400,6) if start is not None else None))
    snapshots = [json.dumps(d['q'],sort_keys=True,indent=2,ensure_ascii=False).splitlines() for d in details]
    differences = '\n'.join(difflib.unified_diff(*snapshots,fromfile='v'+str(observations[0]['version']),tofile='v'+str(observations[1]['version']),lineterm='')) or 'No content differences.'
    return dict(observations=observations,duration_days=round(duration/86400,6) if duration is not None else None,differences=differences,as_of=utc_stamp(now))


def saved_vote(conn, pid, rid):
    row = conn.execute('SELECT vote,reason,comment FROM question_feedback WHERE profile_id=? AND revision_id=?', (pid,rid)).fetchone()
    return dict(row) if row else dict(vote='', reason='', comment='')


def activate(conn, bh, expected):
    """Atomic compare-and-swap; only complete validated immutable banks."""
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT bank_hash FROM active_bank WHERE singleton=1').fetchone()[0]
        if current != expected:
            raise RuntimeError('Active bank changed. Reload before confirming.')
        bank = conn.execute('SELECT * FROM bank_imports WHERE bank_hash=?', (bh,)).fetchone()
        rows = conn.execute('SELECT q.*,r.qid AS revision_qid,r.snapshot_json FROM question_bank q JOIN bank_memberships m ON m.bank_hash=q.bank_hash AND m.qid=q.qid JOIN question_revisions r ON r.id=m.revision_id WHERE q.bank_hash=?', (bh,)).fetchall()
        if not bank or not rows or len(rows) != bank['n_total']:
            raise ValueError('Bank is incomplete.')
        from importer import validate_bank
        validate_bank({'items': [dict(row_snapshot(r), status='PASS') for r in rows]})
        if any(r['qid'] != r['revision_qid'] or any(json.loads(r['snapshot_json']).get(k) != v for k,v in row_snapshot(r).items()) for r in rows):
            raise ValueError('Bank membership does not match validated content.')
        conn.execute('UPDATE active_bank SET bank_hash=? WHERE singleton=1', (bh,))
        conn.execute('INSERT INTO bank_publications(bank_hash,published_at,provenance) VALUES(?,?,?)',(bh,time.time(),'manual activation'))


def legacy_items(bank,rows):
    """Recover optional metadata only if a read-only source exactly matches
    every persisted serving field. Missing/changed sources never replace DB text."""
    persisted = [row_snapshot(r) for r in rows]
    try:
        from importer import validate_bank
        with open(bank['source_path'],encoding='utf-8') as source:
            items = validate_bank(json.load(source))
        by_id = {it['id']:dict(it,task=it.get('task') or '') for it in items}
        if len(items) == len(rows) and all(q['id'] in by_id and all(by_id[q['id']].get(k)==v for k,v in q.items()) for q in persisted):
            return [by_id[q['id']] for q in persisted]
    except (OSError,ValueError,KeyError,TypeError):
        pass
    except Exception as exc:
        from importer import ImportRejected
        if not isinstance(exc,ImportRejected):
            raise
    return persisted


def add_snapshot_identities(conn):
    for attempt in conn.execute('SELECT id,bank_hash,snapshot_json FROM attempts ORDER BY started_at,id').fetchall():
        snapshot = json.loads(attempt['snapshot_json'])
        # Very old snapshots could be a list; leave any non-dict shape untouched.
        questions = snapshot.get('questions', []) if isinstance(snapshot, dict) else []
        changed = False
        for q in questions:
            if 'revision_id' in q:
                continue
            member = conn.execute('SELECT r.* FROM bank_memberships m JOIN question_revisions r ON r.id=m.revision_id WHERE m.bank_hash=? AND m.qid=?',(attempt['bank_hash'],q.get('id'))).fetchone()
            if not member:
                continue
            stored = json.loads(member['snapshot_json'])
            if any(q.get(k) != stored.get(k) for k in ('id','stem','options','correct','rationale','source_reference','domain','section','topic')):
                continue  # preserve unmatched historical snapshots; never mislabel them
            q.update(revision_id=member['id'],revision_version=member['version'],content_fingerprint=member['fingerprint'],bank_hash=attempt['bank_hash'])
            changed = True
        if changed:
            conn.execute('UPDATE attempts SET snapshot_json=? WHERE id=?',(json.dumps(snapshot),attempt['id']))


def migrate(conn):
    conn.executescript(SCHEMA)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        cols = {r['name'] for r in conn.execute('PRAGMA table_info(practice_events)')}
        if 'revision_id' not in cols:
            conn.execute('ALTER TABLE practice_events ADD COLUMN revision_id INTEGER REFERENCES question_revisions(id)')
        legacy = not conn.execute('SELECT 1 FROM active_bank WHERE singleton=1').fetchone()
        for bank in conn.execute('SELECT * FROM bank_imports ORDER BY imported_at,bank_hash').fetchall():
            rows = conn.execute('SELECT * FROM question_bank WHERE bank_hash=? ORDER BY qid',
                                (bank['bank_hash'],)).fetchall()
            missing = conn.execute('SELECT COUNT(*) FROM bank_memberships WHERE bank_hash=?',
                                   (bank['bank_hash'],)).fetchone()[0]
            if not missing:
                add_memberships(conn, bank['bank_hash'], legacy_items(bank,rows), bank['imported_at'])
            if legacy:
                conn.execute('INSERT INTO bank_publications(bank_hash,published_at,provenance) VALUES(?,?,?)',(bank['bank_hash'],bank['imported_at'],'legacy automatic import; publication time inferred from import'))
        # A persisted NULL is intentional; only a first import bootstraps it.
        if not conn.execute('SELECT 1 FROM active_bank WHERE singleton=1').fetchone():
            latest = conn.execute('SELECT bank_hash FROM bank_imports ORDER BY imported_at DESC,bank_hash DESC LIMIT 1').fetchone()
            conn.execute('INSERT INTO active_bank(singleton,bank_hash) VALUES(1,?)',
                         (latest[0] if latest else None,))
        conn.execute('UPDATE practice_events SET revision_id=(SELECT revision_id FROM bank_memberships m WHERE m.bank_hash=practice_events.bank_hash AND m.qid=practice_events.qid) WHERE revision_id IS NULL')
        for member in conn.execute('SELECT m.bank_hash,m.qid,r.snapshot_json FROM bank_memberships m JOIN question_revisions r ON r.id=m.revision_id LEFT JOIN bank_membership_metadata meta ON meta.bank_hash=m.bank_hash AND meta.qid=m.qid WHERE meta.bank_hash IS NULL').fetchall():
            item = json.loads(member['snapshot_json'])
            conn.execute('INSERT INTO bank_membership_metadata(bank_hash,qid,metadata_json) VALUES(?,?,?)',
                         (member['bank_hash'],member['qid'],json.dumps({k:v for k,v in item.items() if k not in CONTENT_FIELDS},sort_keys=True,ensure_ascii=False)))
        add_snapshot_identities(conn)
