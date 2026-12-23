"""
Tests for what the site may show: when an estimate is withheld, how a saved call re-marks
to today's price, and that the nightly transcript queue serves the site's names first.
Synthetic data only; no network.
"""

import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from research import av_transcripts as A
from research import site_view as V

OK = {"eps_build": {"baseline": {"validity_reason": "ok"}}, "post_eps": 9.0, "consensus_eps": 10.0}


def test_estimate_shown_and_gap():
    e = V.estimate_view(OK, 100.0, run_stamp="20260622_1", last_fy_end="2025-12-31")
    assert e["ok"] and round(e["gap_pct"], 6) == -10 and round(e["implied"], 6) == 90 and e["label"] == "Below consensus"
    assert V.estimate_view({**OK, "post_eps": 10.0}, 100.0)["label"] == "In line"


def test_estimate_withheld():
    no = lambda **k: V.estimate_view({**OK, **k}, 100.0)          # noqa: E731
    assert not no(eps_build=None)["ok"]                             # SONY: yen EPS from the old model
    assert not no(eps_build={"baseline": {"validity_reason": "shares=0"}})["ok"]
    assert not no(post_eps=9638.75, consensus_eps=1.19)["ok"]
    assert not no(post_eps=0.02, consensus_eps=-0.13)["ok"]         # sign flip around zero
    assert not no(consensus_eps=None)["ok"] and not no(post_eps=float("nan"))["ok"]
    e = V.estimate_view(OK, 100.0, run_stamp="20260624_200022", last_fy_end="2026-09-03")
    assert not e["ok"] and "since been reported" in e["reason"] and e["eps"] is None


def test_year_just_closed_splits_and_like_for_like():
    e = V.estimate_view(OK, 100.0, run_stamp="20260706_221806", last_fy_end="2026-07-03")
    assert not e["ok"]                                              # WDC: ran three days after year end
    assert V.estimate_view(OK, 100.0, run_stamp="20260622_1", last_fy_end="2026-04-30")["ok"]
    k = V.split_since([["2025-12-18", 5.0], ["2026-08-11", 2.0]], "20260622_120029")
    assert k == 2.0
    e = V.estimate_view(OK, 50.0, split=k)
    assert e["eps"] == 4.5 and e["cons"] == 5.0 and round(e["gap_pct"], 6) == -10 and round(e["implied"], 6) == 45
    now = V.consensus_now
    assert now({"eps_year_ago": 1.94}, {"eps_year_ago": 0.97, "eps_mean": 1.14}, 2.0) == 1.14
    assert now({"eps_year_ago": 1.94}, {"eps_year_ago": 0.97, "eps_mean": 1.14}) is None
    assert now({"eps_year_ago": 8.1}, {"eps_year_ago": 15.0, "eps_mean": 40.24}) is None    # a different year


def _call(run_px=30.77):
    cases = {n: {"target": t} for n, t in (("bull", 46.14), ("base", 31.48), ("bear", 22.72))}
    return {"call": {"stance": "no_edge"}, "live_price": {"price": run_px},
            "scenario_result": {"expected_value": 32.22, "cases": cases}}


def test_call_remarks_to_price():
    at_run = V.call_view(_call())
    assert at_run["stance"] == "no_edge" and round(at_run["ev_return_pct"], 1) == 4.7 and not at_run["moved"]
    now = V.call_view(_call(), 36.08)
    assert now["stance"] == "avoid" and round(now["ev_return_pct"], 1) == -10.7 and now["moved"]
    assert V.call_view(_call(), 27.0)["stance"] == "long" and V.call_view(_call(), 38.0)["stance"] == "short"
    assert V.call_view(None, 10) is None and V.call_view({"call": {}}, 10) is None


def test_results_since_and_superseded():
    assert V.results_since("20261007_225154", ["2026-07-29", "2026-10-28"]) == "2026-10-28"
    assert V.results_since("20261007_225154", ["2026-07-29"]) == ""
    assert V.superseded("20261007_225154", ["2026-10-28"], "2026-11-01")
    assert not V.superseded("20261007_225154", ["2026-07-29"], "2026-11-01")
    assert V.superseded("20260624_143500", [], "2026-12-23")        # no transcript, but two quarters have passed


def test_transcript_queue_serves_site_names_first():
    today = dt.date.today()
    day = lambda n: (today - dt.timedelta(days=n)).isoformat()      # noqa: E731
    calls = lambda: [{"label": f"2026Q{4 - i}", "date": day(20 + 91 * i)} for i in range(4)]   # noqa: E731
    keep = (A.universe, A.all_expected, A.have_labels, A._state)
    try:
        A.universe = lambda: {"SITE": A.RESEARCHED_QUARTERS, "EXTRA": A.EXTRA_QUARTERS}
        A.all_expected = lambda ts: {t: calls() for t in ts}
        A.have_labels = lambda t: set()
        A._state = lambda: {"misses": {}, "days": {}}
        got = [(p, t, c["label"]) for p, t, c in A.plan()]
        assert got[:3] == [(0, "SITE", "2026Q4"), (0, "SITE", "2026Q3"), (1, "EXTRA", "2026Q4")]
        assert [g[0] for g in got] == sorted(g[0] for g in got)
    finally:
        A.universe, A.all_expected, A.have_labels, A._state = keep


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
