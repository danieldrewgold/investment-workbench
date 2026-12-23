"""
What the dashboard may show as a view on a name. Pure functions, no I/O, no model calls.

estimate_view: does a saved run's EPS stand up well enough to print next to consensus?
Runs from before the consensus-anchored EPS bridge (spring 2026) built EPS from raw
financials and got currencies, splits and banks wrong, and saved valuations applied a
next-year multiple to this-year EPS. Those runs keep their page (transcripts, ownership,
press) but their estimate is withheld with the reason.

call_view: re-marks a saved call to today's price. The cases, targets and weighted value
don't depend on the price; the stance and every "vs price" do.
"""

from __future__ import annotations

MAX_GAP = 0.50                 # an EPS view more than 50% from consensus is a data problem until re-run
MIN_CONSENSUS = 0.05           # percentage gaps explode around zero
IN_LINE = 0.02


def _num(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x else None


def estimate_view(d: dict | None, price: float | None = None, *, run_stamp: str = "",
                  last_fy_end: str = "", split: float = 1.0) -> dict:
    """{ok, reason, eps, cons, gap_pct, label, implied}. The market's multiple on a year is
    price / consensus EPS for that year, so our EPS at that multiple moves the price by
    exactly our EPS gap: gap_pct is both. last_fy_end (YYYY-MM-DD): the latest fiscal year
    the company has reported; an estimate made before it closed, or in the weeks
    before it was reported, is for a finished year. split: share splits since the run (2.0 for
    2-for-1), applied to both EPS figures."""
    d = d or {}
    split = split or 1.0
    out = {"ok": False, "reason": "", "eps": None, "cons": _num(d.get("consensus_eps")),
           "gap_pct": None, "label": "", "implied": None}
    ours, cons, build = _num(d.get("post_eps")), out["cons"], d.get("eps_build")
    if not build:
        out["reason"] = "last run used an earlier estimate model"
    elif (build.get("baseline") or {}).get("validity_reason") != "ok":
        out["reason"] = "consensus inputs were incomplete at the last run"
    elif _year_done(run_stamp, last_fy_end):
        out["reason"] = "the fiscal year it forecast has since been reported"
    elif ours is None or cons is None:
        out["reason"] = "no consensus EPS at the last run"
    elif cons < MIN_CONSENSUS or ours <= 0:
        out["reason"] = "EPS too close to zero, or negative, for a P/E view"
    elif abs(ours / cons - 1) > MAX_GAP:
        out["reason"] = "last estimate failed a sanity check"
    else:
        gap = ours / cons - 1
        out.update(ok=True, eps=ours / split, cons=cons / split, gap_pct=gap * 100,
                   label="In line" if abs(gap) < IN_LINE else "Above consensus" if gap > 0 else "Below consensus",
                   implied=price * (1 + gap) if price else None)
    return out


def _year_done(run_stamp: str, last_fy_end: str) -> bool:
    from datetime import date, timedelta
    r = str(run_stamp or "")[:8]
    if not last_fy_end or len(r) != 8 or not r.isdigit():
        return False
    run = date(int(r[:4]), int(r[4:6]), int(r[6:]))
    return date.fromisoformat(last_fy_end) > run - timedelta(days=45)     # year-end results take weeks


def split_since(splits: list | None, run_stamp: str) -> float:
    """Combined split ratio after the run date, from [["2026-08-11", 2.0], ...]."""
    ratio = 1.0
    for day, x in splits or []:
        if day.replace("-", "") > str(run_stamp or "")[:8] and x:
            ratio *= float(x)
    return ratio


def consensus_now(then: dict | None, now: dict | None, split: float = 1.0) -> float | None:
    """Today's consensus EPS for the SAME fiscal year as the run's, else None. The year-ago
    EPS in both snapshots identifies the year (after splits)."""
    a, b = _num((then or {}).get("eps_year_ago")), _num((now or {}).get("eps_year_ago"))
    if a is None or b is None or abs(a / (split or 1.0) - b) > max(0.02, 0.03 * abs(b)):
        return None
    return _num(now.get("eps_mean"))


def call_view(call_res: dict | None, price: float | None = None) -> dict | None:
    """The saved call at `price` (default: the price it was written at)."""
    from research.call.scenarios import conviction_from, stance_from
    sr = (call_res or {}).get("scenario_result") or {}
    c = (call_res or {}).get("call") or {}
    ev, cases = _num(sr.get("expected_value")), sr.get("cases") or {}
    run_px = _num(((call_res or {}).get("live_price") or {}).get("price"))
    px = _num(price) or run_px
    if not c or not ev or not px or not {"bull", "base", "bear"} <= set(cases):
        return None
    ret = {n: (cases[n]["target"] / px - 1) * 100 for n in ("bull", "base", "bear")}
    ev_ret = (ev / px - 1) * 100
    stance = stance_from(ev_ret / 100, ret["bear"] / 100)          # the rule works in fractions
    return {"price": px, "run_price": run_px, "ev": ev, "ev_return_pct": ev_ret, "returns": ret,
            "stance": stance, "run_stance": c.get("stance") or sr.get("stance"),
            "conviction": conviction_from(ev_ret / 100), "moved": bool(run_px) and abs(px / run_px - 1) > 0.005}


def results_since(run_stamp: str, call_dates: list[str]) -> str:
    """Date of the first earnings call after a run ("20261007_225154"), else ""."""
    s = str(run_stamp or "")[:8]
    if len(s) != 8 or not s.isdigit():
        return ""
    day = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return min((x[:10] for x in call_dates if x and x[:10] > day), default="")


def superseded(run_stamp: str, call_dates: list[str], today: str) -> bool:
    """True once results have come out since the run: an earnings call on file after it, or
    more than a quarter gone by (companies report every quarter, transcripts can be missing)."""
    from datetime import date
    if results_since(run_stamp, call_dates):
        return True
    s = str(run_stamp or "")[:8]
    if len(s) != 8 or not s.isdigit():
        return True
    return (date.fromisoformat(today) - date(int(s[:4]), int(s[4:6]), int(s[6:]))).days > 100
