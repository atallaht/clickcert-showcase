"""Bank release discovery, boot safety and admin flip/rollback.

Multi-release infrastructure: every release under banks/<dir>/*.json must
import on boot, the canonical original release must stay active on a fresh or
existing DB (no lexicographic or newest-file surprise), and activation stays an
explicit compare-and-swap admin action with revision-identity continuity.
"""
import json
import os
import sys
from pathlib import Path

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import analytics  # noqa: E402
import db as db_mod  # noqa: E402
import importer as importer_mod  # noqa: E402
import question_quality  # noqa: E402
from test_app import _mk_app, _signup, _csrf  # noqa: E402


def _fixture_release(root, subdir, version, filename='bank.json'):
    """A synthetic release dir mirroring banks/<program>/<file>.json."""
    data = json.loads((Path(WEBAPP) / 'fixtures' / 'fixture-bank.json').read_text())
    data['bank_version'] = version
    directory = Path(root) / 'banks' / subdir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(data))
    return path


def _bank_hash(path):
    data = json.loads(Path(path).read_text())
    items = importer_mod.validate_bank(data, Path(path).name)
    return importer_mod.bank_hash(items, data['bank_version'])


def test_boot_imports_both_releases_and_boots_the_canonical_first(tmp_path):
    """A fresh DB imports every release and boots the canonical original, even
    though banks/lcsw-law-ethics-300/ sorts before banks/lcsw-law-ethics/ in
    plain lexicographic order. Boot never activates or publishes a newer release."""
    import app as app_mod
    canon_path = _fixture_release(tmp_path, 'lcsw-law-ethics', 'BOOT-227')
    newer_path = _fixture_release(tmp_path, 'lcsw-law-ethics-300', 'BOOT-300')
    canon, newer = _bank_hash(canon_path), _bank_hash(newer_path)
    assert canon != newer
    conn = db_mod.connect(str(tmp_path / 'boot.sqlite3'))
    try:
        db_mod.init_db(conn)
        app_mod._auto_import_bank(conn, root=str(tmp_path))
        imported = {r['bank_hash'] for r in conn.execute('SELECT bank_hash FROM bank_imports')}
        assert imported == {canon, newer}
        assert importer_mod.current_bank(conn) == canon   # 227 active on a fresh DB, not the 300
        publications = [r['bank_hash'] for r in conn.execute('SELECT bank_hash FROM bank_publications')]
        assert publications == [canon]                    # the 300 was never auto-published
        provenance = conn.execute('SELECT provenance FROM bank_publications').fetchone()[0]
        assert provenance == 'first bank bootstrap'
        # Re-boot is idempotent and re-points nothing.
        app_mod._auto_import_bank(conn, root=str(tmp_path))
        assert importer_mod.current_bank(conn) == canon
        assert conn.execute('SELECT COUNT(*) FROM bank_imports').fetchone()[0] == 2
        assert [r['bank_hash'] for r in conn.execute('SELECT bank_hash FROM bank_publications')] == [canon]
        # An existing DB with the newer release active is never silently re-pointed.
        question_quality.activate(conn, newer, canon)
        app_mod._auto_import_bank(conn, root=str(tmp_path))
        assert importer_mod.current_bank(conn) == newer
    finally:
        conn.close()


def test_boot_skips_fixture_and_scratch_bank_files(tmp_path):
    """QA/scratch fixtures under banks/ must never ship into a real boot."""
    import app as app_mod
    canon_path = _fixture_release(tmp_path, 'lcsw-law-ethics', 'BOOT-CANON')
    canon = _bank_hash(canon_path)
    _fixture_release(tmp_path, 'fixtures', 'SHOULD-NOT-IMPORT')
    _fixture_release(tmp_path, 'lcsw-law-ethics-300', 'SHOULD-NOT-IMPORT-2', filename='fixture-2.json')
    conn = db_mod.connect(str(tmp_path / 'boot2.sqlite3'))
    try:
        db_mod.init_db(conn)
        app_mod._auto_import_bank(conn, root=str(tmp_path))
        imported = {r['bank_hash'] for r in conn.execute('SELECT bank_hash FROM bank_imports')}
        assert imported == {canon}
    finally:
        conn.close()


def test_admin_bank_releases_listing_flip_and_rollback(tmp_path, monkeypatch):
    """Both releases list on /admin/banks with exactly one Active marker and a
    confirmed CAS activation form; flip and rollback are explicit admin POSTs,
    and shared content keeps one common immutable revision across banks."""
    client, active = _mk_app(tmp_path, monkeypatch)
    _signup(client, email='release-admin@example.com', password='ReleasePass1')
    with db_mod.connect() as conn:
        conn.execute("UPDATE profiles SET role='admin' WHERE email='release-admin@example.com'")
    data = json.loads((Path(WEBAPP) / 'fixtures' / 'fixture-bank.json').read_text())
    data['bank_version'] = 'RELEASE-CAND'
    cand_file = tmp_path / 'release-cand.json'
    cand_file.write_text(json.dumps(data))
    other = _bank_hash(cand_file)
    with db_mod.connect() as conn:
        importer_mod.import_bank(str(cand_file), conn)
        base_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.bank_hash=? AND m.qid=?',
                                (active, 'FIX-001')).fetchone()[0]
        cand_rev = conn.execute('SELECT m.revision_id FROM bank_memberships m WHERE m.bank_hash=? AND m.qid=?',
                                (other, 'FIX-001')).fetchone()[0]
        assert cand_rev == base_rev                       # revision identity across releases
    page = client.get('/admin/banks').data.decode()
    assert active in page and other in page
    for h in (active, other):
        row = next(seg for seg in page.split('<div><strong>')[1:] if h in seg.split('</code>', 1)[0])
        assert ('<strong>Active</strong>' in row) == (h == active)
        assert ('Activate bank' in row) == (h != active)
    assert page.count('Confirm full-bank activation') == 1
    assert client.post('/admin/banks/activate', data=dict(
        csrf_token=_csrf(client), bank_hash=other, expected_active=active)).status_code == 400
    assert client.post('/admin/banks/activate', data=dict(
        csrf_token=_csrf(client), bank_hash=other, expected_active=active,
        confirm='yes')).status_code == 302
    with db_mod.connect() as conn:
        assert importer_mod.current_bank(conn) == other
    page = client.get('/admin/banks').data.decode()
    for h in (active, other):
        row = next(seg for seg in page.split('<div><strong>')[1:] if h in seg.split('</code>', 1)[0])
        assert ('<strong>Active</strong>' in row) == (h == other)
    # Stale compare-and-swap fails loudly.
    assert client.post('/admin/banks/activate', data=dict(
        csrf_token=_csrf(client), bank_hash=other, expected_active=active,
        confirm='yes')).status_code == 409
    # Authorized rollback re-activates the original release.
    assert client.post('/admin/banks/activate', data=dict(
        csrf_token=_csrf(client), bank_hash=active, expected_active=other,
        confirm='yes')).status_code == 302
    with db_mod.connect() as conn:
        assert importer_mod.current_bank(conn) == active
    page = client.get('/admin/banks').data.decode()
    for h in (active, other):
        row = next(seg for seg in page.split('<div><strong>')[1:] if h in seg.split('</code>', 1)[0])
        assert ('<strong>Active</strong>' in row) == (h == active)