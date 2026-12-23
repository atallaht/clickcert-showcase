#!/usr/bin/env python3
"""Importer for the verified LCSW question bank.

Contract (see RESEARCH-AND-DESIGN.md §3.3): input is a JSON file
    {"bank_version": "...", "generated_at": "...", "items": [ ... ]}
where each item has id, stem, options {A..D}, correct (A-D), rationale,
source_reference, domain (Law|Ethics), section (1A|1B|1C|2A|2B|2C),
topic, status == "PASS" (task optional).

Validation is strict: any duplicate ID, invalid letter, missing choice,
missing metadata, wrong section/domain pair, or non-PASS item rejects the
whole import. The import is all-or-nothing and records the bank hash, which
is stored on every completed attempt.

The app NEVER reads draft batch files from Batches/ or Extracted/ directly.
"""
import argparse
import hashlib
import json
import os
import sys
import time
import question_quality as quality

sys.path.insert(0, os.path.dirname(__file__))
from db import connect, init_db  # noqa: E402

VALID_SECTIONS = {"1A", "1B", "1C", "2A", "2B", "2C"}
LAW_SECTIONS = {"1A", "1B", "1C"}
VALID_LETTERS = {"A", "B", "C", "D"}
REQUIRED_FIELDS = [
    "id", "stem", "options", "correct", "rationale", "source_reference",
    "domain", "section", "topic", "status",
]


class ImportRejected(Exception):
    pass


def validate_bank(data, source_name=""):
    errors = []
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ImportRejected(f"{source_name}: top level must be an object with an 'items' list")
    if not data['items']:
        raise ImportRejected(f'{source_name}: bank must contain at least one PASS item')
    seen = set()
    for i, item in enumerate(data["items"]):
        where = f"{source_name} item[{i}]"
        if not isinstance(item,dict):
            raise ImportRejected(f'{where}: item must be an object')
        if not isinstance(item.get('id'),str) or not item['id'].strip():
            raise ImportRejected(f'{where}: id must be a non-empty string')
        for field in ('stem','rationale','source_reference','domain','section','topic'):
            if not isinstance(item.get(field),str) or not item[field].strip():
                errors.append(f'{where}: {field} must be a non-empty string')
        for field in REQUIRED_FIELDS:
            if field not in item or item[field] in (None, ""):
                errors.append(f"{where}: missing field '{field}'")
        if len(errors) > 20:
            break
        qid = item.get("id")
        if qid in seen:
            errors.append(f"{where}: duplicate id {qid!r}")
        seen.add(qid)
        opts = item.get("options")
        if not isinstance(opts, dict) or sorted(opts.keys()) != ["A", "B", "C", "D"] \
                or any(not isinstance(v, str) or not v.strip() for v in opts.values()):
            errors.append(f"{where} ({qid}): options must be exactly A-D, all non-empty")
        if item.get("correct") not in tuple(VALID_LETTERS):
            errors.append(f"{where} ({qid}): correct must be one of A-D")
        if item.get("domain") not in ("Law", "Ethics"):
            errors.append(f"{where} ({qid}): domain must be Law or Ethics")
        if item.get("section") not in tuple(VALID_SECTIONS):
            errors.append(f"{where} ({qid}): section must be one of {sorted(VALID_SECTIONS)}")
        elif item.get("domain") == "Law" and item["section"] not in LAW_SECTIONS:
            errors.append(f"{where} ({qid}): Law item in section {item['section']} (not a Law section)")
        elif item.get("domain") == "Ethics" and item["section"] in LAW_SECTIONS:
            errors.append(f"{where} ({qid}): Ethics item in section {item['section']}")
        if item.get("status") != "PASS":
            errors.append(f"{where} ({qid}): status must be 'PASS' (got {item.get('status')!r})")
        if item.get('task') is not None and not isinstance(item.get('task'),str):
            errors.append(f'{where}: task must be a string when supplied')
    if errors:
        raise ImportRejected("\n".join(errors))
    return data["items"]


def bank_hash(items, bank_version):
    h = hashlib.sha256()
    h.update((bank_version or "").encode())
    for it in sorted(items, key=lambda x: str(x["id"])):
        # Bank identity is the original serving-field hash, independent of
        # question revision fingerprints and import bookkeeping.
        h.update(json.dumps(
            {k: it[k] for k in ('id', 'stem', 'options', 'correct', 'rationale',
                                'source_reference', 'domain', 'section', 'topic')},
            sort_keys=True, separators=(',', ':')).encode())
    return h.hexdigest()[:16]


def import_bank(json_path, conn=None):
    own = conn is None
    conn = conn or connect()
    try:
        with open(json_path) as f:
            data = json.load(f)
        items = validate_bank(data, os.path.basename(json_path))
        version = data.get("bank_version", "unknown")
        bh = bank_hash(items, version)
        existing = conn.execute(
            "SELECT bank_hash FROM bank_imports WHERE bank_hash = ?", (bh,)
        ).fetchone()
        if existing:
            stored = {r['qid']: json.loads(r['snapshot_json']) for r in conn.execute(
                'SELECT m.qid,r.snapshot_json FROM bank_memberships m JOIN question_revisions r ON r.id=m.revision_id WHERE m.bank_hash=?', (bh,))}
            incoming = {it['id']: it for it in items}
            if stored.keys() != incoming.keys() or any(
                    quality.fingerprint(stored[qid]) != quality.fingerprint(incoming[qid])
                    for qid in stored):
                raise ImportRejected('Content differs from immutable bank membership; bump bank_version before importing.')
            counts = json.loads(
                conn.execute("SELECT counts_json FROM bank_imports WHERE bank_hash = ?", (bh,)).fetchone()["counts_json"])
            return bh, counts, False
        counts = {"Law": 0, "Ethics": 0}
        by_section = {s: 0 for s in sorted(VALID_SECTIONS)}
        for it in items:
            counts[it["domain"]] += 1
            by_section[it["section"]] += 1
        with conn:
            conn.executemany(
                "INSERT INTO question_bank (bank_hash, qid, stem, options_json, correct, "
                "rationale, source_reference, domain, section, task, topic) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(bh, it["id"], it["stem"], json.dumps(it["options"], sort_keys=True),
                  it["correct"], it["rationale"], it["source_reference"],
                  it["domain"], it["section"], it.get("task", ""), it["topic"])
                 for it in items],
            )
            conn.execute(
                "INSERT INTO bank_imports (bank_hash, imported_at, source_path, bank_version, "
                "n_total, n_law, n_ethics, counts_json) VALUES (?,?,?,?,?,?,?,?)",
                (bh, time.time(), json_path, version, len(items), counts["Law"],
                 counts["Ethics"], json.dumps(by_section)),
            )
            quality.add_memberships(conn, bh, items, time.time())
            boot = conn.execute("UPDATE active_bank SET bank_hash=? WHERE singleton=1 AND bank_hash IS NULL", (bh,))
            if boot.rowcount:
                conn.execute('INSERT INTO bank_publications(bank_hash,published_at,provenance) VALUES(?,?,?)',(bh,time.time(),'first bank bootstrap'))
        return bh, by_section, True
    finally:
        if own:
            conn.close()


def current_bank(conn):
    row = conn.execute(
        "SELECT bank_hash FROM active_bank WHERE singleton=1"
    ).fetchone()
    return row["bank_hash"] if row else None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("bank_json", help="Path to the verified export JSON")
    ap.add_argument("--db", help="Override SQLite path")
    args = ap.parse_args()
    conn = connect(args.db) if args.db else connect()
    init_db(conn)
    try:
        bh, counts, imported = import_bank(args.bank_json, conn)
        state = "imported" if imported else "already present"
        print(f"bank {bh} [{state}]: {counts}")
    except ImportRejected as e:
        print("IMPORT REJECTED:\n" + str(e), file=sys.stderr)
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()