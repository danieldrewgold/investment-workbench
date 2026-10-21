"""
EDGAR filing index for the dilution module (no LLM).

`all_filings(cik)` returns every filing in the submissions history, including the
older pages under `filings.files`, as flat dicts. `index_capital_filings` stores the
ones that can change the share count or its financing in source_document, keyed by
accession, so Phase 2 extraction can find them:
  8-K with Items 1.01, 2.03, 3.02 or 8.01; 424B* supplements; S-3; S-4; DEF 14A.

    python -m ingestion.loaders.edgar_filing_index EOSE
"""

from __future__ import annotations

import sys

from ingestion.loaders._edgar_utils import resolve_cik, sec_get

ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
CAPITAL_8K_ITEMS = {"1.01", "2.03", "3.02", "8.01"}
CAPITAL_FORMS = ("S-3", "S-3/A", "S-3ASR", "S-4", "S-4/A", "DEF 14A")

_sub_cache: dict[str, dict] = {}


def submissions(cik: str) -> dict:
    cik = cik.zfill(10)
    if cik not in _sub_cache:
        _sub_cache[cik] = sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json").json()
    return _sub_cache[cik]


def _rows(block: dict) -> list[dict]:
    keys = [k for k, v in block.items() if isinstance(v, list)]
    return [dict(zip(keys, vals)) for vals in zip(*(block[k] for k in keys))]


def all_filings(cik: str, *, since: str = "2000-01-01") -> list[dict]:
    """Every filing (newest first) with accession, form, filingDate, reportDate, items,
    primaryDocument and a url to the primary document."""
    sub = submissions(cik)
    rows = _rows((sub.get("filings") or {}).get("recent") or {})
    for page in (sub.get("filings") or {}).get("files") or []:
        if page.get("filingTo", "9999") < since:
            continue
        rows += _rows(sec_get(f"https://data.sec.gov/submissions/{page['name']}").json())
    out = []
    for r in rows:
        if r.get("filingDate", "") < since:
            continue
        acc = r["accessionNumber"]
        r["folder"] = f"{ARCHIVES}/{int(cik)}/{acc.replace('-', '')}"
        r["url"] = f"{r['folder']}/{r.get('primaryDocument', '')}"
        out.append(r)
    return sorted(out, key=lambda r: (r["filingDate"], r["accessionNumber"]), reverse=True)


def is_capital_filing(r: dict) -> bool:
    form = r.get("form", "")
    if form in ("8-K", "8-K/A"):
        items = {i.strip() for i in (r.get("items") or "").split(",")}
        return bool(items & CAPITAL_8K_ITEMS)
    return form.startswith("424B") or form in CAPITAL_FORMS


def latest_periodic(cik: str) -> dict | None:
    """Most recent 10-K / 10-Q (or 20-F / 40-F) filing."""
    for r in all_filings(cik, since="2015-01-01"):
        if r["form"] in ("10-K", "10-Q", "20-F", "40-F", "10-K/A", "10-Q/A"):
            return r
    return None


def index_capital_filings(ticker: str, db=None, *, since: str = "2020-01-01") -> dict:
    from core.provenance.database import RunContext, init_db
    from research.dilution import store as S
    db = db or init_db()
    cik = resolve_cik(ticker)
    if not cik:
        raise ValueError(f"{ticker}: no SEC CIK")
    sub = submissions(cik)
    rows = [r for r in all_filings(cik, since=since) if is_capital_filing(r)]
    with RunContext(db, "filing_index", {"ticker": ticker.upper()}) as run:
        cid = S.company_id(db, cik=cik, ticker=ticker, name=sub.get("name", ""),
                           fiscal_year_end=sub.get("fiscalYearEnd"))
        for r in rows:
            S.filing_doc(db, accession=r["accessionNumber"], cik=cik, form=r["form"], filed=r["filingDate"],
                         company=cid, run_id=run.run_id, url=r["url"],
                         meta={"items": r.get("items") or "", "report_date": r.get("reportDate") or ""})
        db.commit()
    by_form: dict[str, int] = {}
    for r in rows:
        k = r["form"] if not r["form"].startswith("424B") else "424B*"
        by_form[k] = by_form.get(k, 0) + 1
    return {"filings": len(rows), "by_form": by_form}


if __name__ == "__main__":
    for t in sys.argv[1:]:
        print(t, index_capital_filings(t))
