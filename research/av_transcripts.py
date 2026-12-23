"""
Earnings call transcripts from Alpha Vantage (EARNINGS_CALL_TRANSCRIPT), on the
key the workbench already has. Replaces the lapsed EarningsCall.biz source.

No model calls. The free tier allows ~25 requests a day (shared with the
financials step), so transcripts arrive by a nightly trickle: `nightly()` spends
at most `max_calls` requests, newest calls first, then backfills older quarters.

Quarter labels: Alpha Vantage uses FISCAL labels ("2026Q4" = Microsoft's fiscal Q4
2026, the June quarter). They're derived without spending an AV request: each
earnings 8-K (Item 2.02) on EDGAR marks a call; the quarter it reports is the last
period end before it (10-Q/10-K report dates, or the next expected one).

January year-ends are ambiguous: Home Depot calls the Oct 2026 quarter FY2026,
CrowdStrike calls it FY2027, and Alpha Vantage follows neither rule consistently. So
files are stored under the COMPANY's own fiscal year (from SEC data), both AV labels
are tried, and a transcript is accepted only if the call's own opening states that
year. A call that turns out to be last year's is filed as last year's.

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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "transcripts_av"
STATE = STORE / "_state.json"
UNIVERSE_FILE = ROOT / "data" / "transcript_universe.txt"
DAG_CACHE = ROOT / "data" / "dag_cache"
RESEARCHED_QUARTERS = 12
EXTRA_QUARTERS = 2              # extras exist for analyst coverage: the latest calls show who covers them
NAMING = STORE / "_naming.json"
MISS_BACKOFF_DAYS = (3, 7, 21, 90)   # wait after the 1st, 2nd, 3rd, later misses: some names never hold calls
PACE_SECONDS = 13                # AV free tier: stay under 5 requests a minute
FRESH_CALL_GRACE_DAYS = 4        # AV posts calls a few days after they happen


_naming_lock = threading.Lock()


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
    off = year_offset(ticker, calls, cik)
    for c in calls:
        c["av_label"] = c["label"]                       # end-year form; AV may use either
        c["label"] = shift(c["label"], off)              # the company's own fiscal year
    return calls


def shift(label: str, years: int) -> str:
    return f"{int(label[:4]) + years}Q{label[-1]}"


def year_offset(ticker: str, calls: list[dict], cik: str | None = None) -> int:
    """Company fiscal-year naming minus our end-year label: -1 for Dick's / Home Depot
    (named by the start year), 0 for most. Learned from EarningsCall-era quarters whose
    call date matches an earnings 8-K, else from the fiscal year the company reports to
    the SEC (only January/February year-ends are ambiguous)."""
    _, cached = _cached_quarters(ticker)
    for q in cached:
        qd = str(q.get("date") or "")[:10]
        for c in calls if qd else []:
            if abs((dt.date.fromisoformat(c["date"]) - dt.date.fromisoformat(qd)).days) <= 3 \
                    and int(c["label"][-1]) == int(q.get("quarter") or 0):
                return int(q.get("year") or 0) - int(c["label"][:4])
    if cik and calls and _ambiguous(calls[0].get("fye")):
        return _sec_naming(ticker, cik, calls[0]["fye"])
    return 0


def _ambiguous(fye: str | None) -> bool:
    return "0108" <= (fye or "1231") <= "0307"


def _sec_naming(ticker: str, cik: str, fye: str) -> int:
    from ingestion.loaders._edgar_utils import sec_get
    from ingestion.loaders.edgar_xbrl_facts import fiscal_quarter
    t = ticker.upper()
    with _naming_lock:
        try:
            known = json.loads(NAMING.read_text(encoding="utf-8"))
        except Exception:
            known = {}
    if t in known:
        return int(known[t])
    d = sec_get(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/Assets.json").json()
    f = max((x for u in d["units"].values() for x in u if x.get("fy")), key=lambda x: (x["filed"], x["end"]))
    off = int(f["fy"]) - fiscal_quarter(f["end"], fye)[0]
    if off not in (-1, 0):
        off = 0
    with _naming_lock:
        try:
            known = json.loads(NAMING.read_text(encoding="utf-8"))
        except Exception:
            known = {}
        known[t] = off
        STORE.mkdir(parents=True, exist_ok=True)
        NAMING.write_text(json.dumps(known, indent=1), encoding="utf-8")
    return off


# --------------------------------------------------------------------------
# Which year is this call really from?
# --------------------------------------------------------------------------

_ORD = {1: "first", 2: "second", 3: "third", 4: "fourth"}
_MON = "January|February|March|April|May|June|July|August|September|October|November|December"


def _year(tok: str) -> int:
    n = int(re.sub(r"\D", "", tok))
    return n + 2000 if n < 100 else n


def stated_year(text: str, quarter: int) -> int | None:
    """The fiscal year the call gives for its own quarter in its opening ("Third
    Quarter Fiscal 2026", "Fiscal Year 2026 Fourth Quarter", "Q3 2026"). None if unsaid."""
    head = (text or "")[:8000].replace("\u2019", "'")
    yr = r"(20\d\d|'\d\d|(?<=fiscal )\d\d|(?<=fiscal year )\d\d)"
    q = rf"(?:{_ORD[quarter]}[- ]quarter|\bQ{quarter}\b)"
    gap = rf"(?:(?!{_MON})[^.\d]){{0,40}}?"
    comparison = r"compared|versus|\bvs\b|relative to|growth|increase|decrease|\bthan\b|\bover\b|year[- ]ago|prior"
    hits = [m for pat in (q + gap + yr,
                          r"(?:fiscal(?: year)?|FY) ?" + r"(20\d\d|'?\d\d)" + r"[ ,]{1,2}" + q)
            for m in re.finditer(pat, head, re.I)
            if not re.search(comparison, head[max(0, m.start() - 60):m.start()], re.I)]
    return _year(min(hits, key=lambda m: m.start()).group(1)) if hits else None


def check_year(text: str, label: str, date: str) -> str:
    """'ok' | 'stale' (the previous year's call) | 'unknown' for a transcript that is
    supposed to be `label` (company fiscal year), held around `date`."""
    for m in re.findall(rf"(?:{_MON}) \d{{1,2}}, 20\d\d", (text or "")[:8000]) if date else []:
        try:                                              # a date just before the call settles it
            gap = (dt.date.fromisoformat(date) - dt.datetime.strptime(m.title(), "%B %d, %Y").date()).days
        except ValueError:
            continue
        if -3 <= gap <= 60:
            return "ok"
    y, want = stated_year(text, int(label[-1])), int(label[:4])
    if y == want:
        return "ok"
    if y == want - 1:
        return "stale"
    dates = [int(m) for m in re.findall(rf"(?:{_MON}) \d{{1,2}}, (20\d\d)", (text or "")[:8000])]
    if date and dates:
        return "ok" if max(dates) >= int(date[:4]) else "stale"
    return "unknown"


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
    """Newest transcripts cache file and its non-Alpha-Vantage quarters (AV ones are
    always taken from the store, so a relabelled call never lingers here)."""
    files = sorted(glob.glob(str(DAG_CACHE / ticker.upper() / "transcripts_*.json")), key=os.path.getmtime)
    if not files:
        return None, []
    try:
        out = json.loads(Path(files[-1]).read_text(encoding="utf-8")).get("output") or {}
        return Path(files[-1]), [q for q in (out.get("raw_quarters") or [])
                                if isinstance(q, dict) and q.get("text") and q.get("source") != "alphavantage"]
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

def _save(t: str, label: str, date: str, segs: list[dict]) -> None:
    p = _path(t, label)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(to_quarter(segs, symbol=t, label=label, date=date)), encoding="utf-8")


def fetch_one(ticker: str, call: dict, state: dict | None = None, *, prior: dict | None = None) -> str:
    """Fetch one call into the store. Returns 'ok' | 'miss'. Raises AVLimit.
    Every AV request is counted in state["days"]. `prior` is the same quarter a year
    earlier: a transcript that proves to be that call is filed there."""
    t = ticker.upper()
    state = state if state is not None else _state()
    form = state.setdefault("av_form", {})               # which label form AV proved to use for this name
    av = call.get("av_label") or call["label"]
    labels = list(dict.fromkeys([av, call["label"]]))
    if t in form and len(labels) == 2:
        labels = [labels[form[t]]]
    today = dt.date.today().isoformat()
    for i, lab in enumerate(labels):
        if i:
            time.sleep(PACE_SECONDS)
        state["days"][today] = state["days"].get(today, 0) + 1
        segs = fetch_av(t.replace(".", "-"), lab)
        if not segs:
            continue
        two = av != call["label"]
        verdict = "ok" if not _ambiguous(call.get("fye")) else \
            check_year(" ".join(x.get("content") or "" for x in segs), call["label"], call["date"])
        if verdict == "stale":
            if two and lab == call["label"]:
                form[t] = 0                               # that label is last year's call: AV uses the other form
            if prior and not _path(t, prior["label"]).exists():
                _save(t, prior["label"], prior["date"], segs)
            continue
        if verdict == "unknown" and two and lab == call["label"]:
            continue                                      # can't prove it isn't last year's
        if two and verdict == "ok":
            form[t] = labels.index(lab) if len(labels) == 2 else form[t]
        _save(t, call["label"], call["date"], segs)
        state["misses"].pop(f"{t}:{call['label']}", None)
        return "ok"
    k = f"{t}:{call['label']}"
    state["misses"][k] = {"last": today, "n": _miss(state["misses"].get(k))[1] + 1}
    return "miss"


def _miss(m) -> tuple[str, int]:
    """(last tried, times tried). Entries written before backoff are bare dates that
    had been retried every 3 days; treat them as twice missed."""
    if not m:
        return "", 0
    return (m, 2) if isinstance(m, str) else (m["last"], int(m["n"]))


def _due(m, today: dt.date) -> bool:
    last, n = _miss(m)
    return not n or (today - dt.date.fromisoformat(last)).days >= MISS_BACKOFF_DAYS[min(n, len(MISS_BACKOFF_DAYS)) - 1]


def _warm_ciks() -> None:
    """Load every ticker's CIK with one download (resolve_cik fetches the list per name)."""
    from ingestion.loaders import _edgar_utils as E
    try:
        for e in E.sec_get("https://www.sec.gov/files/company_tickers.json").json().values():
            E._cik_cache.setdefault(e["ticker"].upper(), str(e["cik_str"]).zfill(10))
    except Exception:
        pass


def all_expected(tickers: list[str]) -> dict[str, list[dict]]:
    """expected_calls for many names. Parallel, but sec_get still caps the request rate."""
    _warm_ciks()

    def one(t):
        try:
            return t, expected_calls(t)
        except Exception:
            return t, []
    with ThreadPoolExecutor(6) as ex:
        return dict(ex.map(one, tickers))


def plan(max_items: int = 5000) -> list[tuple[int, str, dict]]:
    """Wanted calls in priority order, without any AV request:
    0 = a researched name's latest call, or its first two (its page is on the site)
    1 = an extra name's call from the last 45 days
    2 = an extra name's latest call (breadth: who covers it)
    3 = backfill researched names toward 12 quarters
    4 = an extra name's older calls"""
    st, today = _state(), dt.date.today()
    want: list[tuple[int, str, dict]] = []
    uni = universe()
    expected = all_expected(list(uni))
    for t, keep in uni.items():
        calls = expected[t]
        have = have_labels(t)
        for i, c in enumerate(calls[:keep]):
            if c["label"] in have:
                continue
            age = (today - dt.date.fromisoformat(c["date"])).days
            if age < FRESH_CALL_GRACE_DAYS:
                continue
            if not _due(st["misses"].get(f"{t}:{c['label']}"), today):
                continue
            c["prior"] = next((x for x in calls if x["label"] == shift(c["label"], -1)), None)
            extra = keep == EXTRA_QUARTERS
            if extra:
                pri = 1 if age <= 45 else 2 if i == 0 else 4
            else:
                pri = 0 if i == 0 or len(have) < 2 and i < 2 else 3
            want.append((pri, t, c))
    want.sort(key=lambda w: (w[0], -int(w[2]["date"].replace("-", ""))))
    return want[:max_items]


def nightly(max_calls: int = 20, log=print) -> dict:
    """Spend at most max_calls AV requests on the most useful missing calls, then
    publish the tickers that changed. Stops early on the AV quota."""
    st = _state()
    today = dt.date.today().isoformat()
    got, missed, changed, stopped = 0, 0, set(), ""
    wanted = plan()
    for _, t, c in wanted:
        if st["days"].get(today, 0) >= max_calls:
            break
        try:
            res = fetch_one(t, c, st, prior=c.get("prior"))
        except AVLimit as e:
            stopped = re.sub(r"API key as \w+", "API key", str(e))
            break
        except Exception as e:
            log(f"  transcripts {t} {c['label']}: {type(e).__name__}: {e}")
            continue
        changed.add(t)
        got += res == "ok"
        missed += res != "ok"
        time.sleep(PACE_SECONDS)
    changed = {t for t in changed if stored(t)}
    for t in sorted(changed):
        publish(t)
    st["days"] = {d: n for d, n in st["days"].items() if d >= (dt.date.today() - dt.timedelta(days=14)).isoformat()}
    _save_state(st)
    out = {"fetched": got, "not_yet_available": missed, "tickers_updated": sorted(changed),
           "remaining_wanted": len(wanted) - got, "stopped": stopped}
    log(f"transcripts: {out}")
    return out


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--plan" in a:
        p = plan()
        print(f"{len(p)} wanted calls (priority 0 = site names first):")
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
