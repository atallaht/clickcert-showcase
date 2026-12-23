#!/usr/bin/env python3
"""Generate the synthetic fixture bank for the LCSW study web app.

75 items, exact 12/12/9/12/18/12 section distribution, Law/Ethics 33/42.
Content is intentionally SYNTHETIC (generic professional-conduct trivia about a
fictional licensing regime) so no official or bank question is copied or echoed.
"""
import json
import random
import sys
from pathlib import Path

SECTIONS = {"1A": 12, "1B": 12, "1C": 9, "2A": 12, "2B": 18, "2C": 12}
LAW_SECTIONS = {"1A", "1B", "1C"}   # 33 items total
TOPICS = {
    "1A": ["Fixture: consent records", "Fixture: disclosure notices"],
    "1B": ["Fixture: mandatory incident reports", "Fixture: danger warnings"],
    "1C": ["Fixture: scope of registration", "Fixture: record retention"],
    "2A": ["Fixture: competence attestation", "Fixture: conflicts of interest"],
    "2B": ["Fixture: client welfare duties", "Fixture: service continuity"],
    "2C": ["Fixture: fee schedules", "Fixture: advertising claims"],
}

def make_items():
    rng = random.Random(42)
    items = []
    n = 0
    for sec, quota in SECTIONS.items():
        for i in range(quota):
            n += 1
            domain = "Law" if sec in LAW_SECTIONS else "Ethics"
            topic = TOPICS[sec][i % 2]
            correct = "ABCD"[rng.randrange(4)]
            letters = ["A", "B", "C", "D"]
            # correct-index option text pattern so fixture keys are stable but varied
            opts = {}
            for L in letters:
                tag = "REQUIRED" if L == correct else "NOT required"
                opts[L] = f"Fixture option {L}: the registrant {tag} in scenario {n:03d} under the fictional code."
            items.append({
                "id": f"FIX-{n:03d}",
                "stem": (f"[FIXTURE — synthetic study item, not real exam content] "
                         f"Under the fictional Model Registration Code (fixture statute "
                         f"{sec}.{i+1}), scenario {n:03d}: a registrant must choose the "
                         f"procedure that the fictional code requires in this situation. "
                         f"Which option matches fixture rule {sec}-{i+1}?"),
                "options": opts,
                "correct": correct,
                "rationale": (f"Fixture rationale {n:03d}: the synthetic rule {sec}-{i+1} "
                              f"requires the action stated in option {correct}. This text "
                              f"exists only to exercise the app and cites no real source."),
                "source_reference": f"Fixture Source (not a real document), fixture page {n}, rule {sec}-{i+1}",
                "domain": domain,
                "section": sec,
                "task": f"T{sec[0]}{i}",
                "topic": topic,
                "status": "PASS",
            })
    return items

def fixture_bank():
    return {
        "bank_version": "FIXTURE-1.0",
        "generated_at": "fixture",
        "note": "SYNTHETIC fixture bank for app testing only — not real study content.",
        "items": make_items(),
    }


def main():
    root = Path(__file__).resolve().parents[1]
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "fixtures" / "fixture-bank.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    bank = fixture_bank()
    with out.open("x", encoding="utf-8") as f:
        json.dump(bank, f, ensure_ascii=False, indent=1)
    print(f"Wrote {len(bank['items'])} synthetic test items to {out}")

if __name__ == "__main__":
    main()