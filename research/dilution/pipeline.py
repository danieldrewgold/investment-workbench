"""
DAG entry points for the dilution module (called from research/dag/steps.py).

  dilution              free: refresh Phase 1 EDGAR data (facts, capital-filing index,
                        antidilutive table, cover count, Form 4 history). Runs in
                        refresh_data and the filing watcher too.
  dilution_instruments  paid: Phase 2 instrument extraction (Opus 5.5), only in full
                        research runs. Free mode skips it before any request; filings
                        already extracted are read from cache, so a re-run only pays
                        for new filings.

Both return {"summary", "corpus_text", ...} like the other signal steps, and never
raise: a failure comes back as {"error": ...} so the rest of the run continues.
"""

from __future__ import annotations


def refresh_phase1(ticker: str, *, verbose: bool = False) -> dict:
    from core.provenance.database import init_db
    from ingestion.loaders import edgar_antidilutive, edgar_filing_index, edgar_xbrl_facts
    from ingestion.loaders.edgar_form4_loader import load_form4_history
    from research.dilution.facts import load_facts, save_antidilutive

    t = ticker.upper()
    db = init_db()
    out: dict = {"ticker": t, "errors": []}

    def step(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out["errors"].append(f"{name}: {type(e).__name__}: {str(e)[:160]}")

    step("facts", lambda: edgar_xbrl_facts.load(t, db))
    step("filings", lambda: edgar_filing_index.index_capital_filings(t, db))
    ad = None
    try:
        ad = edgar_antidilutive.fetch_antidilutive(t)
        save_antidilutive(t, ad)
        if ad.get("cover"):
            out["instance_cover"] = edgar_xbrl_facts.store_instance_cover(db, t, ad)
    except Exception as e:
        out["errors"].append(f"antidilutive: {type(e).__name__}: {str(e)[:160]}")
    step("form4", lambda: load_form4_history(t, db))

    f = load_facts(t, db)
    cover = f.latest_cover() if f else None
    out["cover"] = cover
    out["antidilutive_by_category"] = (ad or {}).get("by_category") or {}
    out["summary"] = _phase1_summary(t, cover, out["antidilutive_by_category"])
    out["corpus_text"] = ""            # the per-share math (Phase 3) writes the brief text
    out["has_data"] = bool(cover)
    return out


def _phase1_summary(t: str, cover: dict | None, by_cat: dict) -> str:
    if not cover:
        return f"{t}: no SEC share data"
    s = f"{t}: {cover['shares'] / 1e6:,.1f}M shares (cover page {cover['as_of']})"
    if by_cat:
        total = sum(by_cat.values())
        s += f"; {total / 1e6:,.1f}M antidilutive securities excluded from EPS"
    return s


def run_instruments(ticker: str, *, budget_usd: float | None = None) -> dict:
    from research.dilution import instruments as I
    t = ticker.upper()
    try:
        run = I.run_extraction(t, budget_usd=budget_usd or I.DEFAULT_BUDGET_USD)
    except Exception as e:
        return {"ticker": t, "error": f"{type(e).__name__}: {str(e)[:200]}", "summary": "", "corpus_text": ""}
    insts = I.load_instruments(t)
    run["outstanding"] = [{k: i.get(k) for k in (
        "instrument_type", "name", "principal", "conversion_price", "strike", "shares_underlying",
        "maturity_date", "settlement", "remaining_capacity", "confidence", "verified", "source_accession")}
        for i in insts]
    run["corpus_text"] = corpus_text(t, insts)
    run["summary"] = (f"{t}: {len(insts)} outstanding dilutive instruments"
                      + (f" ({run['calls']} new extraction call(s), ${run['usd']:.2f})" if run.get("calls") else "")
                      + (f"; skipped: {'; '.join(run['skipped'])}" if run.get("skipped") else ""))
    return run


def _m(x: float | None, unit: str = "") -> str:
    if x is None:
        return "n/s"
    if abs(x) >= 1e9:
        return f"{x / 1e9:,.2f}B{unit}"
    if abs(x) >= 1e6:
        return f"{x / 1e6:,.1f}M{unit}"
    return f"{x:,.0f}{unit}"


def corpus_text(ticker: str, insts: list[dict]) -> str:
    """Instrument table for the research brief. Empty when there's nothing dilutive, so
    the brief stays silent on clean names. 'n/s' = not stated in the filing."""
    if not insts:
        return ""
    lines = [f"=== POTENTIALLY DILUTIVE INSTRUMENTS ({ticker}, extracted from SEC filings; "
             f"n/s = not stated, never inferred) ==="]
    for i in insts:
        bits = [i["instrument_type"].replace("_", " "), i["name"]]
        if i.get("principal") is not None:
            bits.append(f"principal ${_m(i['principal'])}")
        if i.get("conversion_price") is not None:
            bits.append(f"converts at ${i['conversion_price']:,.2f}")
        if i.get("strike") is not None:
            bits.append(f"strike ${i['strike']:,.2f}")
        if i.get("shares_underlying") is not None:
            bits.append(f"{_m(i['shares_underlying'])} shares underlying")
        if i.get("remaining_capacity") is not None:
            bits.append(f"${_m(i['remaining_capacity'])} capacity left")
        if i.get("maturity_date"):
            bits.append(f"matures/expires {i['maturity_date']}")
        if i.get("settlement"):
            bits.append(f"settles {i['settlement'].replace('_', ' ')}")
        tox = i.get("toxic_features") or []
        if tox:
            bits.append("TOXIC: " + ", ".join(tox))
        bits.append(f"[{i['source_accession']}, conf {float(i.get('confidence') or 0):.2f}"
                    + (", verified" if i.get("verified") else "") + "]")
        lines.append("- " + "; ".join(bits))
    return "\n".join(lines)
