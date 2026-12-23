"""Prospective students need product scope and limits, not implementation details."""
from pathlib import Path
import json
import re

import db
import importer
import question_quality

from test_app import _mk_app


def test_landing_presents_free_and_paid_plans(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    html = client.get('/').get_data(as_text=True)
    pricing_match = re.search(r'<section id="pricing".*?</section>', html, re.S)
    assert pricing_match is not None
    pricing = pricing_match.group(0)
    free = re.search(r'<article[^>]*aria-label="[^"]*Free[^"]*".*?</article>', pricing, re.S)
    paid = re.search(r'<article[^>]*price-card-paid[^>]*>.*?</article>', pricing, re.S)
    assert free is not None and paid is not None
    # Owner card feedback: the plan cards keep no Free/Paid headings; the
    # description moves below the price, above the benefit list.
    assert '<h3' not in pricing
    for text in ('Find your focus', '$0', 'to get started',
                 'Limited access to practice questions', 'Gauge your readiness',
                 'Identify areas that need more practice'):
        assert text in free.group(0)
    for text in ('The complete toolkit', '$29', 'one-time', 'Full question bank access',
                 'Unlimited practice', 'Timed mock exams', 'Full analytics view',
                 'Limited promotion'):
        assert text in paid.group(0)
    assert re.search(r'<del[^>]*class="price-original"[^>]*>\s*\$49\s*</del>', paid.group(0))
    assert 'Full analytics view' not in free.group(0)
    assert 'href="/register"' in free.group(0)
    assert 'href="/purchase"' in paid.group(0)
    for removed in ('Current promotion', 'No payment needed', 'Regular price',
                    'Free while in beta', 'Free during beta', 'all study tools during beta'):
        assert removed not in html
    assert 'Mock exam scores cannot predict or guarantee' in html


def test_landing_answers_student_decisions(tmp_path, monkeypatch):
    monkeypatch.delenv("LCSW_STAGE", raising=False)
    client, _ = _mk_app(tmp_path, monkeypatch)
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for useful in (
        "Practice for the California LCSW",
        "Choose what to study",
        "75 questions in 90 minutes",
        "Can ClickCert replace all of my exam prep?",
        "ASWB Clinical exam",
        "cannot predict or guarantee",
        "Illustrative study plan",
        "the same question bank",
        "Privacy Policy</a>",
    ):
        assert useful in html
    for misleading in (
        "clock that lives on the server", "server-side", "vibes-based",
        "no third-party analytics", "Nothing is sold or shared",
        "in under a minute", "Ewing v. Goldstein", "§4980.96",
    ):
        assert misleading not in html
    assert 'href="/register"' in html
    assert 'href="/login"' in html
    assert 'href="/privacy"' in html
    assert 'href="/terms"' in html


def _count_claims(html):
    """The landing's two active-bank count claims: proof-bar number + coverage sentence."""
    proof = re.search(r'<span class="proof-num">([0-9,]+)</span><span>original questions</span>', html)
    sentence = re.search(r'The ([0-9,]+) original questions cover all six sections', html)
    return proof.group(1) if proof else None, sentence.group(1) if sentence else None


def test_landing_question_count_tracks_the_active_bank(tmp_path, monkeypatch):
    """Owner decision: show the actual active bank count dynamically — never a
    pinned or audited/verified count — including after a flip and rollback."""
    client, bank = _mk_app(tmp_path, monkeypatch)
    with db.connect() as conn:
        base_count = conn.execute('SELECT COUNT(*) FROM question_bank WHERE bank_hash=?',
                                  (bank,)).fetchone()[0]
        data = json.loads(Path('fixtures/fixture-bank.json').read_text())
        data['bank_version'] = 'LANDING-NEXT'
        data['items'] = data['items'][:-1]        # a different real count, still >= 5 per section
        path = tmp_path / 'landing-next.json'
        path.write_text(json.dumps(data))
        next_bank = importer.import_bank(str(path), conn)[0]
        next_count = base_count - 1
        assert next_count != base_count
        html = client.get('/').get_data(as_text=True)
        proof, sentence = _count_claims(html)
        assert (proof, sentence) == (str(base_count), str(base_count))
        # Flip to the second release: the public claim follows the active bank.
        question_quality.activate(conn, next_bank, bank)
        html = client.get('/').get_data(as_text=True)
        proof, sentence = _count_claims(html)
        assert (proof, sentence) == (str(next_count), str(next_count))
        assert str(base_count) not in (proof, sentence)
        # Rollback to the original release restores the original count.
        question_quality.activate(conn, bank, next_bank)
        html = client.get('/').get_data(as_text=True)
        proof, sentence = _count_claims(html)
        assert (proof, sentence) == (str(base_count), str(base_count))


def test_landing_without_active_bank_claims_no_question_count(tmp_path, monkeypatch):
    """No active bank: no count to show, so the landing claims no number
    rather than inventing a stale one."""
    client, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    html = client.get('/').get_data(as_text=True)
    assert 'original questions</span>' not in html
    assert 'original questions cover' not in html
