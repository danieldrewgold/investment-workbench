"""
Dilution & alignment module CLI.

    python scripts/dilution.py EOSE RKLB --phase 1     # load EDGAR facts, filing index, antidilutive table, Form 4s; report coverage

Phase 1 is free (SEC only, no model calls) and runs under free mode.
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from core import free_mode  # noqa: E402

KEY_METRICS = ["revenue", "gross_profit", "operating_income", "ocf", "capex", "cash", "interest_expense",
               "sbc", "buybacks", "equity_issued", "stockholders_equity", "shares_basic_wtd", "shares_diluted_wtd"]


def phase1(ticker: str) -> None:
    free_mode.enable()
    from core.provenance.database import init_db
    from ingestion.loaders import edgar_antidilutive, edgar_filing_index, edgar_xbrl_facts
    from ingestion.loaders.edgar_form4_loader import load_form4_history
    from research.dilution.facts import load_facts, save_antidilutive

    db = init_db()
    t = ticker.upper()
    print(f"\n=== {t} ===")
    print("facts:   ", edgar_xbrl_facts.load(t, db))
    print("filings: ", edgar_filing_index.index_capital_filings(t, db))
    ad = edgar_antidilutive.fetch_antidilutive(t)
    save_antidilutive(t, ad)
    if ad.get("cover"):
        print("cover:   ", edgar_xbrl_facts.store_instance_cover(db, t, ad))
    print("antidil: ", ad.get("form"), ad.get("period_end"), ad.get("source"),
          {k: f"{v / 1e6:.1f}M" for k, v in (ad.get("by_category") or {}).items()})
    print("form 4:  ", load_form4_history(t, db))

    f = load_facts(t, db)
    print("\ncoverage (quarters, first..last):")
    for m in KEY_METRICS:
        pts = f.series.get(m) or []
        derived = sum("derived" in p.note for p in pts)
        span = f"{pts[0].period_end}..{pts[-1].period_end}" if pts else "-"
        print(f"  {m:20s} {len(pts):3d}  {span:23s}" + (f"  ({derived} derived from YTD)" if derived else ""))

    c = f.latest_cover()
    print("\nshare count check:")
    if c:
        print(f"  latest cover page: {c['shares'] / 1e6:,.1f}M as of {c['as_of']} ({c['accession']})")
        wtd = f.last("shares_basic_wtd")
        if wtd:
            print(f"  latest basic weighted: {wtd[0].value / 1e6:,.1f}M for quarter ending {wtd[0].period_end}")
        try:
            import yfinance as yf
            so = (yf.Ticker(t).info or {}).get("sharesOutstanding")
            if so:
                gap = so / c["shares"] - 1
                print(f"  yfinance sharesOutstanding: {so / 1e6:,.1f}M ({gap:+.1%} vs cover)"
                      + ("  <- gap > 5%: issuance or buybacks since the cover date" if abs(gap) > 0.05 else ""))
        except Exception as e:
            print(f"  yfinance check skipped: {type(e).__name__}")
    else:
        print("  no cover-page share count found")


def main() -> None:
    args = sys.argv[1:]
    phase = args[args.index("--phase") + 1] if "--phase" in args else "1"
    tickers = [a for a in args if not a.startswith("--") and a != phase]
    if phase == "1":
        for t in tickers:
            phase1(t)
    else:
        sys.exit(f"phase {phase} not built yet")


if __name__ == "__main__":
    main()
