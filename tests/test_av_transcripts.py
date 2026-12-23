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
    orig = A._cached_quarters
    try:
        # Dick's style: our end-year label is FY2027 Q2, the cache calls it 2026 Q2
        A._cached_quarters = lambda t: (None, [_q(2026, 2, date="2026-08-25")])
        calls = [{"label": "2027Q2", "date": "2026-08-26"}, {"label": "2027Q1", "date": "2026-05-27"}]
        assert A.year_offset("DKS", calls) == -1
        A._cached_quarters = lambda t: (None, [])
        assert A.year_offset("NEW", calls) == 0                   # nothing to learn from
    finally:
        A._cached_quarters = orig


def test_ambiguous_year_ends():
    assert A._ambiguous("0131") and A._ambiguous("0201") and A._ambiguous("0228")
    assert not any(A._ambiguous(f) for f in ("1231", "0102", "0630", "0331", None))


def test_stated_year():
    y = A.stated_year
    assert y("Welcome to the Home Depot Third Quarter 2025 Earnings Call.", 3) == 2025
    assert y("Best Buy's third quarter fiscal '26 earnings call", 3) == 2026
    assert y("the Microsoft Fiscal Year 2026 Fourth Quarter Earnings Conference Call", 4) == 2026
    assert y("Third quarter earnings. EBITDA increased 3.9% compared with Q3 2025.", 3) is None      # year-ago comparison
    assert y("growth of nearly 8% in the third quarter of 2025", 3) is None
    assert y("third quarter ended November 1, 2025", 3) is None   # a calendar date, not a fiscal year


def test_check_year():
    c = A.check_year
    assert c("our Third Quarter 2025 call", "2026Q3", "2026-11-17") == "stale"
    assert c("our Third Quarter 2026 call", "2026Q3", "2026-11-18") == "ok"
    assert c("third quarter ended November 1, 2025", "2026Q3", "2026-11-20") == "stale"
    assert c("Good morning.", "2026Q3", "2026-11-20") == "unknown"
    # Buckle: prior-year figures come first, but the call's own dates place it
    assert c("third quarter fiscal 2024 sales; as of November 21, 2025", "2025Q3", "2025-11-21") == "ok"


def _fetch(replies, call, prior=None, state=None):
    """Run fetch_one against canned AV replies ({label: opening text}); returns (result, state, asked, saved)."""
    import tempfile
    orig = (A.STORE, A.fetch_av, A.time.sleep)
    asked, state = [], state or {"misses": {}, "days": {}}
    with tempfile.TemporaryDirectory() as d:
        try:
            A.STORE = Path(d)
            A.time.sleep = lambda s: None

            def fake(sym, lab):
                asked.append(lab)
                return [{"speaker": "Operator", "title": "", "content": replies[lab]}] if lab in replies else []
            A.fetch_av = fake
            res = A.fetch_one("FIXT", call, state, prior=prior)
            saved = {k: v["date"] for k, v in A.stored("FIXT").items()}
        finally:
            A.STORE, A.fetch_av, A.time.sleep = orig
    return res, state, asked, saved


CALL = {"label": "2026Q3", "av_label": "2027Q3", "date": "2026-11-17", "fye": "0131"}
PRIOR = {"label": "2025Q3", "date": "2025-11-18"}


def test_last_years_call_is_never_saved_as_this_years():
    res, st, asked, saved = _fetch({"2026Q3": "Third Quarter 2025 Earnings Call"}, CALL, PRIOR)
    assert res == "miss" and saved == {"2025Q3": "2025-11-18"}    # kept, under the quarter it belongs to
    assert asked == ["2027Q3", "2026Q3"] and sum(st["days"].values()) == 2      # both requests counted
    res, st, asked, saved = _fetch({"2027Q3": "Third Quarter 2026 Earnings Call"}, CALL, PRIOR, st)
    assert res == "ok" and asked == ["2027Q3"] and saved == {"2026Q3": "2026-11-17"}
    assert not st["misses"]


def test_start_year_label_accepted_when_the_call_confirms_it():
    res, st, asked, saved = _fetch({"2026Q3": "Target third quarter 2026 earnings"}, CALL, PRIOR)
    assert res == "ok" and saved == {"2026Q3": "2026-11-17"} and st["av_form"] == {"FIXT": 1}
    res, _, _, saved = _fetch({"2026Q3": "Good morning."}, CALL, PRIOR)
    assert res == "miss" and saved == {}                          # unprovable: not saved


def test_miss_backoff():
    import datetime as dt
    d = dt.date(2026, 12, 22)
    ago = lambda n: (d - dt.timedelta(days=n)).isoformat()       # noqa: E731
    assert A._due(None, d)
    assert not A._due({"last": ago(2), "n": 1}, d) and A._due({"last": ago(3), "n": 1}, d)
    assert not A._due({"last": ago(20), "n": 3}, d) and A._due({"last": ago(21), "n": 3}, d)
    assert not A._due({"last": ago(60), "n": 9}, d)
    assert not A._due(ago(3), d) and A._due(ago(7), d)            # entries from before backoff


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
