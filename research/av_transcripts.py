"""
Earnings call transcripts from Alpha Vantage (EARNINGS_CALL_TRANSCRIPT), on the
key the workbench already has. Replaces the lapsed EarningsCall.biz source.

No model calls. The free tier allows ~25 requests a day (shared with the
financials step), so transcripts arrive by a nightly trickle: `nightly()` spends
at most `max_calls` requests, newest calls first, then backfills older quarters.

Quarter labels: Alpha Vantage uses FISCAL labels ("2026Q4" = Microsoft's fiscal Q4
2026, the June quarter). They're derived without spending an AV request: each
earnings 8-K (Item 2.02) on EDGAR marks a call; the quarter it reports is the last
period end before it (10-Q/10-K report dates, or the next expected one), labelled
with the company's fiscal year end.

Storage: one JSON per call under data/transcripts_av/<TICKER>/<YYYY>Q<Q>.json, in
the raw-quarter shape the dashboard and jobdash already read. `publish(ticker)`
merges those with whatever is already cached (EarningsCall-era quarters are kept;
a quarter is never replaced by a shorter text) into data/dag_cache/<T>/transcripts_*.json.

Universe: every researched name (data/results) plus any tickers listed in
data/transcript_universe.txt (one per line, "#" comments) — names you want
transcripts for (e.g. analyst coverage) without a research run. Extras keep the
latest EXTRA_QUARTERS calls; researched names keep 12.

    python -m research.av_transcripts CMG 2026Q2        # fetch one call
    python -m research.av_transcripts --nightly 20      # what the 2am job runs
    python -m research.av_transcripts --plan            # what the next nights would fetch (no AV calls)
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "transcripts_av"
STATE = STORE / "_state.json"
UNIVERSE_FILE = ROOT / "data" / "transcript_universe.txt"
DAG_CACHE = ROOT / "data" / "dag_cache"
RESEARCHED_QUARTERS = 12
EXTRA_QUARTERS = 2              # extras exist for analyst coverage: the latest calls show who covers them
MISS_RETRY_DAYS = 3              # a call AV does not have yet is retried after this
FRESH_CALL_GRACE_DAYS = 4        # AV posts calls a few days after they happen


class AVLimit(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Alpha Vantage
# --------------------------------------------------------------------------

def _key() -> str:
    import core.env  # noqa: F401  (loads .env)
    k = os.environ.get("ALPHA_VANTAGE_API_KEY", "")
    if not k:
        raise RuntimeError("ALPHA_VANTAGE_API_KEY not set")
    return k


def fetch_av(symbol: str, label: str, _tries: int = 4) -> list[dict]:
    """Raw AV transcript segments for one fiscal quarter label ("2026Q2"). [] when AV
    doesn't have it. A burst warning ("1 request per second") waits and retries;
    only the daily cap raises AVLimit."""
    for attempt in range(_tries):
        r = httpx.get("https://www.alphavantage.co/query", timeout=60,
                      params={"function": "EARNINGS_CALL_TRANSCRIPT", "symbol": symbol, "quarter": label,
                              "apikey": _key()})
        d = r.json()
        note = d.get("Information") or d.get("Note") or d.get("Error Message")
        if not note or d.get("transcript"):
            return d.get("transcript") or []
        # The burst warning ("...more sparingly (1 request per second)...") also says
        # "remove all daily rate limits", so test it before the daily cap.
        if re.search(r"per second|per minute|sparingly|frequency", note, re.I):
            time.sleep(15 * (attempt + 1))
            continue
        if re.search(r"requests per day", note, re.I):
            raise AVLimit(note[:200])
        return []
    raise AVLimit("still rate-limited after retries")


def to_quarter(segments: list[dict], *, symbol: str, label: str, date: str) -> dict:
    """AV segments -> the raw-quarter dict the transcripts step, dashboard and jobdash use."""
    from research.transcript_fetcher import _detect_qa_start
    speakers = [{"name": (s.get("speaker") or "Speaker").strip(), "title": (s.get("title") or "").strip(),
                 "text": (s.get("content") or "").strip()} for s in segments if (s.get("content") or "").strip()]
    text = " ".join(f"{s['name']}: {s['text']}" for s in speakers)
    fy, fq = int(label[:4]), int(label[-1])
    return {"quarter": fq, "year": fy, "date": date,
            "source_url": f"https://www.alphavantage.co/query?function=EARNINGS_CALL_TRANSCRIPT&symbol={symbol}&quarter={label}",
            "text": text, "char_count": len(text), "speakers": speakers, "qa_start": _detect_qa_start(speakers),
            "source": "alphavantage"}


# --------------------------------------------------------------------------
# Which calls exist (EDGAR, free)
# --------------------------------------------------------------------------

def expected_calls(ticker: str, *, since: str = "2023-01-01") -> list[dict]:
    """[{label, period_end, date}] newest first: one per earnings 8-K (Item 2.02)."""
    from ingestion.loaders._edgar_utils import resolve_cik
    from ingestion.loaders.edgar_filing_index import all_filings, submissions
    from ingestion.loaders.edgar_xbrl_facts import fiscal_quarter

    cik = resolve_cik(ticker.replace(".", "-")) or resolve_cik(ticker)
    if not cik:
        return []
    fye = submissions(cik).get("fiscalYearEnd")
    filings = all_filings(cik, since=since)
    period_ends = sorted({r["reportDate"] for r in filings
                          if r["form"] in ("10-Q", "10-K") and r.get("reportDate")})
    earnings = sorted((r for r in filings if r["form"] == "8-K" and "2.02" in (r.get("items") or "")),
                      key=lambda r: r["filingDate"])
    out: dict[str, dict] = {}
    for r in earnings:
        d = r["filingDate"]
        known = [p for p in period_ends if p < d and (dt.date.fromisoformat(d) - dt.date.fromisoformat(p)).days <= 100]
        if known:
            pe = known[-1]
        elif period_ends and period_ends[-1] < d:   # reported before its 10-Q exists: next expected quarter end
            pe = (dt.date.fromisoformat(period_ends[-1]) + dt.timedelta(days=91)).isoformat()
            if pe >= d:
                continue
        else:
            continue
        fy, fq = fiscal_quarter(pe, fye)
        label = f"{fy}Q{fq}"
        out.setdefault(label, {"label": label, "period_end": pe, "date": d, "fye": fye})   # first release
    calls = sorted(out.values(), key=lambda c: c["date"], reverse=True)
    off = year_offset(ticker, calls)
    if off:
        for c in calls:
            c["label"] = f"{int(c['label'][:4]) + off}Q{c['label'][-1]}"
    return calls


def year_offset(ticker: str, calls: list[dict]) -> int:
    """Fiscal-year naming differs for January year-ends (Dick's names FY2026 by its
    start, G-III by its end). Learn the offset from cached quarters whose call date
    matches an earnings 8-K, else from a past successful AV fetch (state)."""
    st = _state().get("year_offset", {})
    if ticker.upper() in st:
        return int(st[ticker.upper()])
    _, cached = _cached_quarters(ticker)
    for q in cached:
        qd = str(q.get("date") or "")[:10]
        if not qd:
            continue
        for c in calls:
            if abs((dt.date.fromisoformat(c["date"]) - dt.date.fromisoformat(qd)).days) <= 3                     and int(c["label"][-1]) == int(q.get("quarter") or 0):
                return int(q.get("year") or 0) - int(c["label"][:4])
    return 0


# --------------------------------------------------------------------------
# Store, state, universe
# --------------------------------------------------------------------------

def _path(ticker: str, label: str) -> Path:
    return STORE / ticker.upper() / f"{label}.json"


def stored(ticker: str) -> dict[str, dict]:
    out = {}
    for p in (STORE / ticker.upper()).glob("*Q?.json"):
        try:
            out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return out


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"misses": {}, "days": {}}


def _save_state(s: dict) -> None:
    STORE.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1), encoding="utf-8")


def universe() -> dict[str, int]:
    """ticker -> quarters to keep."""
    out = {os.path.basename(f).split("_")[0]: RESEARCHED_QUARTERS
           for f in glob.glob(str(ROOT / "data" / "results" / "*.json"))}
    out.pop("", None)
    if UNIVERSE_FILE.exists():
        for ln in UNIVERSE_FILE.read_text(encoding="utf-8").splitlines():
            t = ln.split("#", 1)[0].strip().upper()
            if t:
                out.setdefault(t, EXTRA_QUARTERS)
    return out


def _cached_quarters(ticker: str) -> tuple[Path | None, list[dict]]:
    files = sorted(glob.glob(str(DAG_CACHE / ticker.upper() / "transcripts_*.json")), key=os.path.getmtime)
    if not files:
        return None, []
    try:
        out = json.loads(Path(files[-1]).read_text(encoding="utf-8")).get("output") or {}
        return Path(files[-1]), [q for q in (out.get("raw_quarters") or []) if isinstance(q, dict) and q.get("text")]
    except Exception:
        return Path(files[-1]), []


def have_labels(ticker: str) -> set[str]:
    """Fiscal labels already available (AV store + cached EarningsCall quarters)."""
    _, cached = _cached_quarters(ticker)
    return set(stored(ticker)) | {f"{q.get('year')}Q{q.get('quarter')}" for q in cached}


# --------------------------------------------------------------------------
# Merge into the transcripts cache (what the dashboard + jobdash read)
# --------------------------------------------------------------------------

def merge(existing: list[dict], new: list[dict], keep: int = RESEARCHED_QUARTERS) -> list[dict]:
    """Union by (year, quarter); the longer text wins; newest first; at most `keep`. Pure."""
    by: dict[tuple, dict] = {}
    for q in list(existing) + list(new):
        k = (int(q.get("year") or 0), int(q.get("quarter") or 0))
        if k not in by or len(q.get("text") or "") > len(by[k].get("text") or ""):
            by[k] = q
    return [by[k] for k in sorted(by, reverse=True)][:max(keep, 1)]


def publish(ticker: str, keep: int | None = None) -> int:
    """Write the merged quarters into the newest transcripts cache file (created if
    none). Returns the number of quarters now on file."""
    from research.transcript_fetcher import _digest_quarters
    t = ticker.upper()
    keep = keep or universe().get(t, RESEARCHED_QUARTERS)
    path, cached = _cached_quarters(t)
    quarters = merge(cached, list(stored(t).values()), keep=max(keep, len(cached)))
    if not quarters:
        return 0
    text = _digest_quarters(quarters) or ""
    if path is None:
        from research.dag.core import stable_hash
        path = DAG_CACHE / t / f"transcripts_{stable_hash(t, 'av-transcripts')}.json"
        doc = {"step": "transcripts", "cache_key": path.stem.split("_", 1)[1]}
    else:
        doc = json.loads(path.read_text(encoding="utf-8"))
    doc["written_at"] = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    doc["output"] = {"text": text, "raw_quarters": quarters, "error": "", "char_count": len(text),
                     "n_raw_quarters": len(quarters)}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)
    return len(quarters)


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def fetch_one(ticker: str, call: dict, state: dict | None = None) -> str:
    """Fetch one call into the store. Returns 'ok' | 'miss'. Raises AVLimit."""
    t = ticker.upper()
    segs = fetch_av(t.replace(".", "-"), call["label"])
    state = state if state is not None else _state()
    offsets = state.setdefault("year_offset", {})
    if not segs and t not in offsets and str(call.get("fye") or "")[:2] in ("01", "02")             and not _cached_quarters(t)[1]:
        alt = f"{int(call['label'][:4]) - 1}Q{call['label'][-1]}"       # the start-year naming
        segs = fetch_av(t.replace(".", "-"), alt)
        if segs:
            offsets[t] = -1
            call = dict(call, label=alt)
    if segs and t not in offsets:
        offsets[t] = 0
    if not segs:
        state["misses"][f"{t}:{call['label']}"] = dt.date.today().isoformat()
        return "miss"
    q = to_quarter(segs, symbol=t, label=call["label"], date=call["date"])
    p = _path(t, call["label"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(q), encoding="utf-8")
    state["misses"].pop(f"{t}:{call['label']}", None)
    return "ok"


def plan(max_items: int = 400) -> list[tuple[int, str, dict]]:
    """Wanted calls in priority order, without any AV request:
    0 = any name's call from the last 45 days
    1 = an extra name's latest call (breadth: who covers it)
    2 = backfill researched names toward 12 quarters
    3 = an extra name's older calls"""
    st, today = _state(), dt.date.today()
    want: list[tuple[int, str, dict]] = []
    for t, keep in universe().items():
        try:
            calls = expected_calls(t)
        except Exception:
            continue
        have = have_labels(t)
        for i, c in enumerate(calls[:keep]):
            if c["label"] in have:
                continue
            age = (today - dt.date.fromisoformat(c["date"])).days
            if age < FRESH_CALL_GRACE_DAYS:
                continue
            missed = st["misses"].get(f"{t}:{c['label']}")
            if missed and (today - dt.date.fromisoformat(missed)).days < MISS_RETRY_DAYS:
                continue
            extra = keep == EXTRA_QUARTERS
            pri = 0 if age <= 45 else (1 if extra and i == 0 else 3 if extra else 2)
            want.append((pri, t, c))
    want.sort(key=lambda w: (w[0], -int(w[2]["date"].replace("-", ""))))
    return want[:max_items]


def nightly(max_calls: int = 20, log=print) -> dict:
    """Spend at most max_calls AV requests on the most useful missing calls, then
    publish the tickers that changed. Stops early on the AV quota."""
    st = _state()
    today = dt.date.today().isoformat()
    used_today = st["days"].get(today, 0)
    budget = max(0, max_calls - used_today)
    got, missed, changed, stopped = 0, 0, set(), ""
    for _, t, c in plan():
        if budget <= 0:
            break
        try:
            res = fetch_one(t, c, st)
        except AVLimit as e:
            stopped = str(e)
            break
        except Exception as e:
            log(f"  transcripts {t} {c['label']}: {type(e).__name__}: {e}")
            continue
        budget -= 1
        st["days"][today] = st["days"].get(today, 0) + 1
        if res == "ok":
            got += 1
            changed.add(t)
        else:
            missed += 1
        time.sleep(13)                                   # AV free tier: stay under 5 requests/minute
    for t in sorted(changed):
        publish(t)
    st["days"] = {d: n for d, n in st["days"].items() if d >= (dt.date.today() - dt.timedelta(days=14)).isoformat()}
    _save_state(st)
    out = {"fetched": got, "not_yet_available": missed, "tickers_updated": sorted(changed),
           "remaining_wanted": len(plan()), "stopped": stopped}
    log(f"transcripts: {out}")
    return out


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--plan" in a:
        p = plan()
        print(f"{len(p)} wanted calls (priority 0 = recent):")
        for pri, t, c in p[:60]:
            print(f"  {pri} {t:6s} {c['label']}  call {c['date']}")
    elif "--nightly" in a:
        n = a[a.index("--nightly") + 1] if len(a) > a.index("--nightly") + 1 else "20"
        nightly(int(n))
    elif len(a) == 2:
        t, label = a[0].upper(), a[1].upper()
        call = next((c for c in expected_calls(t) if c["label"] == label),
                    {"label": label, "date": ""})
        print(t, label, fetch_one(t, call), "->", publish(t), "quarters on file")
    else:
        print(__doc__)
