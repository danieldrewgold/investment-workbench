"""
Tests for the Alpha Vantage transcript source: merge rules (never shrink, longer text
wins, newest first), the raw-quarter shape the dashboard and jobdash read, and the
fiscal-year offset calibration. Synthetic data only; no network.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from research import av_transcripts as A


def _q(year, quarter, n=100, date=""):
    return {"year": year, "quarter": quarter, "date": date, "text": "x" * n, "char_count": n}


def test_merge_never_shrinks_and_longer_wins():
    old = [_q(2026, 1, 500), _q(2025, 4, 400)]
    new = [_q(2026, 2, 300), _q(2026, 1, 200)]
    m = A.merge(old, new, keep=12)
    assert [(q["year"], q["quarter"]) for q in m] == [(2026, 2), (2026, 1), (2025, 4)]
    assert m[1]["char_count"] == 500                          # the shorter re-fetch did not replace it
    assert A.merge(old, [], keep=12) == old                   # an empty fetch leaves the cache intact


def test_merge_keep_limit():
    qs = [_q(2020 + i // 4, i % 4 + 1) for i in range(20)]
    m = A.merge(qs, [], keep=12)
    assert len(m) == 12 and (m[0]["year"], m[0]["quarter"]) == (2024, 4)


def test_to_quarter_shape():
    segs = [{"speaker": "Operator", "title": "Operator", "content": "Welcome to the call."},
            {"speaker": "Jane CEO", "title": "Chief Executive Officer", "content": "Prepared remarks."},
            {"speaker": "Operator", "title": "Operator",
             "content": "We will now begin the question-and-answer session. Our first question comes from Sam Analyst with Big Bank."},
            {"speaker": "Sam Analyst", "title": "Analyst", "content": "Thanks for the question."},
            {"speaker": "Empty", "title": "", "content": "  "}]
    q = A.to_quarter(segs, symbol="FIXT", label="2027Q1", date="2026-10-22")
    assert (q["year"], q["quarter"], q["date"]) == (2027, 1, "2026-10-22")
    assert [s["name"] for s in q["speakers"]] == ["Operator", "Jane CEO", "Operator", "Sam Analyst"]
    assert q["text"].startswith("Operator: Welcome") and q["char_count"] == len(q["text"])
    assert "alphavantage.co" in q["source_url"] and q["qa_start"] == 2


def test_year_offset_learned_from_cached_dates():
    orig_cached, orig_state = A._cached_quarters, A._state
    try:
        A._state = lambda: {"misses": {}, "days": {}}
        # Dick's style: we derive FY2027 Q2, the cache (EarningsCall) calls it 2026 Q2
        A._cached_quarters = lambda t: (None, [_q(2026, 2, date="2026-08-25")])
        calls = [{"label": "2027Q2", "date": "2026-08-26"}, {"label": "2027Q1", "date": "2026-05-27"}]
        assert A.year_offset("DKS", calls) == -1
        A._cached_quarters = lambda t: (None, [])
        assert A.year_offset("NEW", calls) == 0                   # nothing to learn from
        A._state = lambda: {"year_offset": {"NEW": -1}}
        assert A.year_offset("NEW", calls) == -1                  # remembered from a past fetch
    finally:
        A._cached_quarters, A._state = orig_cached, orig_state


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS {name}")
        except Exception as e:
            failed += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"\nResults: {len(tests) - failed} passed, {failed} failed out of {len(tests)}")
    sys.exit(1 if failed else 0)
