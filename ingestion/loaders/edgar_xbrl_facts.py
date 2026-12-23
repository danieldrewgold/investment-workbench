"""
SEC XBRL companyfacts -> quarterly fact series in workbench.db (no LLM).

One request per ticker (data.sec.gov/api/xbrl/companyfacts). For each metric a
tag fallback list is merged PERIOD BY PERIOD (filers switch tags over the years,
e.g. Revenues -> RevenueFromContractWithCustomer...). Flow metrics reported only
year-to-date (cash flow, SBC) are turned into single quarters by subtracting the
prior year-to-date value with the same start; Q4 = FY - 9M. When the same period
is reported in several filings, the latest-filed value wins (restatements).

Writes: company, reporting_period, metric_definition, company_metric_series
(source_document = the filing that reported it) and share_count_snapshot
(cover / basic_wtd / diluted_wtd).

    python -m ingestion.loaders.edgar_xbrl_facts EOSE
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import date

from ingestion.loaders._edgar_utils import resolve_cik, sec_get

SINCE = "2020-01-01"

# metric -> (tag fallbacks in priority order, kind, unit). kind: flow | instant | shares_flow.
# A tag is "taxonomy:Name" (default us-gaap); a leading "-" flips the sign (net
# interest reported as a negative). ifrs-full tags cover foreign filers' 20-F/6-K years.
METRICS: dict[str, tuple[list[str], str, str]] = {
    "revenue": (["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                 "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                 "ifrs-full:Revenue"], "flow", "USD"),
    "cost_of_revenue": (["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold",
                         "ifrs-full:CostOfSales"], "flow", "USD"),
    "gross_profit": (["GrossProfit", "ifrs-full:GrossProfit"], "flow", "USD"),
    "operating_income": (["OperatingIncomeLoss", "ifrs-full:ProfitLossFromOperatingActivities"], "flow", "USD"),
    "ocf": (["NetCashProvidedByUsedInOperatingActivities",
             "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
             "ifrs-full:CashFlowsFromUsedInOperatingActivities"], "flow", "USD"),
    "capex": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
               "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"], "flow", "USD"),
    "cash": (["CashAndCashEquivalentsAtCarryingValue",
              "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
              "ifrs-full:CashAndCashEquivalents"], "instant", "USD"),
    "interest_expense": (["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
                          "InterestExpenseRelatedParty", "-InterestIncomeExpenseNonoperatingNet",
                          "ifrs-full:FinanceCosts"], "flow", "USD"),
    "sbc": (["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense",
             "ifrs-full:ExpenseFromSharebasedPaymentTransactionsWithEmployees"], "flow", "USD"),
    "buybacks": (["PaymentsForRepurchaseOfCommonStock",
                  "ifrs-full:PaymentsToAcquireOrRedeemEntitysShares"], "flow", "USD"),
    "equity_issued": (["ProceedsFromIssuanceOfCommonStock", "ProceedsFromIssuanceOrSaleOfEquity",
                       "ProceedsFromIssuanceOfCommonStockNetOfIssuanceCosts",
                       "ifrs-full:ProceedsFromIssuingShares"], "flow", "USD"),
    "stockholders_equity": (["StockholdersEquity",
                             "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                             "ifrs-full:Equity"], "instant", "USD"),
    "shares_basic_wtd": (["WeightedAverageNumberOfSharesOutstandingBasic",
                          "ifrs-full:WeightedAverageShares"], "shares_flow", "shares"),
    "shares_diluted_wtd": (["WeightedAverageNumberOfDilutedSharesOutstanding",
                            "ifrs-full:AdjustedWeightedAverageShares"], "shares_flow", "shares"),
}
FORMS = ("10-K", "10-Q", "20-F", "40-F", "6-K", "10-KT", "10-QT")


def _tag(spec: str) -> tuple[str, str, float]:
    sign = -1.0 if spec.startswith("-") else 1.0
    spec = spec.lstrip("-")
    ns, _, name = spec.rpartition(":")
    return ns or "us-gaap", name, sign


@dataclass
class QValue:
    end: str
    start: str | None
    value: float
    accn: str
    filed: str
    form: str
    tag: str
    derived: bool = False          # quarter computed from year-to-date values


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _latest(facts: list[dict]) -> dict[tuple, dict]:
    """(start, end) -> the latest-filed fact for that span."""
    out: dict[tuple, dict] = {}
    for f in facts:
        k = (f.get("start"), f["end"])
        if k not in out or f["filed"] > out[k]["filed"]:
            out[k] = f
    return out


def quarterize(facts: list[dict], kind: str, tag: str = "") -> dict[str, QValue]:
    """period_end -> single-quarter value. Pure (no I/O), unit-tested.

    flow:        3-month facts as reported; missing quarters derived as YTD(end) - YTD(prev end, same start)
    shares_flow: 3-month facts only (weighted averages can't be differenced)
    instant:     value at each balance-sheet date
    """
    spans = _latest(facts)
    out: dict[str, QValue] = {}
    if kind == "instant":
        for (_, end), f in spans.items():
            out[end] = QValue(end, None, float(f["val"]), f["accn"], f["filed"], f.get("form", ""), tag)
        return out

    for (start, end), f in spans.items():
        if start and 75 <= _days(start, end) <= 120:
            out[end] = QValue(end, start, float(f["val"]), f["accn"], f["filed"], f.get("form", ""), tag)
    if kind == "shares_flow":
        return out

    by_start: dict[str, list[tuple[str, dict]]] = {}
    for (start, end), f in spans.items():
        if start and _days(start, end) <= 380:
            by_start.setdefault(start, []).append((end, f))
    for start, items in by_start.items():
        items.sort()
        prev_end, prev_val = None, 0.0
        for end, f in items:
            span = _days(start, end)
            if end not in out:
                if prev_end is None and 75 <= span <= 120:
                    pass                                    # already a quarter
                elif prev_end is not None and 75 <= _days(prev_end, end) <= 120:
                    out[end] = QValue(end, prev_end, float(f["val"]) - prev_val, f["accn"], f["filed"],
                                      f.get("form", ""), tag, derived=True)   # cite the year-to-date filing
            prev_end, prev_val = end, float(f["val"])
    return out


def merge_tags(tag_series: list[dict[str, QValue]]) -> dict[str, QValue]:
    """First tag in priority order that has the period wins, period by period."""
    out: dict[str, QValue] = {}
    for series in tag_series:
        for end, qv in series.items():
            out.setdefault(end, qv)
    return out


def cover_shares(dei: dict) -> list[dict]:
    """dei:EntityCommonStockSharesOutstanding per filing. companyfacts drops the class
    dimension, so several classes on one filing show as several facts: sum them."""
    facts = ((dei.get("EntityCommonStockSharesOutstanding") or {}).get("units") or {}).get("shares") or []
    by_accn: dict[str, dict] = {}
    for f in facts:
        a = by_accn.setdefault(f["accn"], {"end": f["end"], "accn": f["accn"], "filed": f["filed"],
                                           "form": f.get("form", ""), "vals": set()})
        if f["end"] == a["end"]:
            a["vals"].add(float(f["val"]))
    return sorted(({"end": a["end"], "accn": a["accn"], "filed": a["filed"], "form": a["form"],
                    "value": sum(a["vals"]), "n_classes": len(a["vals"])} for a in by_accn.values()),
                  key=lambda r: r["end"])


def fiscal_quarter(period_end: str, fye_mmdd: str | None) -> tuple[int, int]:
    """(fiscal_year, fiscal_quarter) for a quarter ending on period_end, given the
    fiscal year end as MMDD (submissions JSON). 52/53-week ends within a week count."""
    d = date.fromisoformat(period_end)
    fye = fye_mmdd or "1231"
    fye_m = int(fye[:2])
    if int(fye[2:] or 31) <= 7:                           # 52/53-week year ending early in a month
        fye_m = (fye_m - 2) % 12 + 1                      # (DPZ "0102", WDC "0703") = previous month
    shift = 0 if d.day >= 24 else -1                      # a 52/53-week quarter may end a few days early
    m = (d.month + shift - 1) % 12 + 1
    y = d.year - (1 if d.month + shift < 1 else 0)
    months_after_fye = (m - fye_m) % 12
    q = max(1, min(4, (months_after_fye + 2) // 3)) if months_after_fye else 4
    fy = y if m <= fye_m else y + 1
    return fy, q


def fetch(ticker: str) -> dict:
    """Pull companyfacts + submissions metadata. Returns the parsed series (no DB)."""
    cik = resolve_cik(ticker)
    if not cik:
        raise ValueError(f"{ticker}: no SEC CIK")
    facts = sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json").json()
    sub = sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json").json()
    taxonomies = facts.get("facts") or {}
    series: dict[str, dict[str, QValue]] = {}
    for metric, (tags, kind, unit) in METRICS.items():
        per_tag = []
        for spec in tags:
            ns, tag, sign = _tag(spec)
            units = ((taxonomies.get(ns) or {}).get(tag) or {}).get("units") or {}
            rows = [dict(f, val=sign * f["val"]) for f in units.get(unit, [])
                    if f["end"] >= SINCE and f.get("form", "").split("/")[0] in FORMS]
            if rows:
                per_tag.append(quarterize(rows, kind, spec))
        series[metric] = merge_tags(per_tag)
    # gross profit = revenue - cost of revenue where the filer doesn't tag it
    for end, rv in series["revenue"].items():
        cr = series["cost_of_revenue"].get(end)
        if end not in series["gross_profit"] and cr:
            series["gross_profit"][end] = QValue(end, rv.start, rv.value - cr.value, rv.accn, rv.filed, rv.form,
                                                 "derived:revenue-cost_of_revenue", derived=True)
    return {"ticker": ticker.upper(), "cik": cik, "name": sub.get("name") or facts.get("entityName") or "",
            "fye": sub.get("fiscalYearEnd"), "series": series,
            "cover": [c for c in cover_shares((facts.get("facts") or {}).get("dei") or {}) if c["end"] >= SINCE]}


def store(db, data: dict, run_id: str) -> dict:
    """Write a fetch() result to workbench.db. Returns row counts."""
    from research.dilution import store as S
    cid = S.company_id(db, cik=data["cik"], ticker=data["ticker"], name=data["name"], fiscal_year_end=data["fye"])
    docs: dict[str, str] = {}

    def doc(accn, form, filed):
        if accn not in docs:
            docs[accn] = S.filing_doc(db, accession=accn, cik=data["cik"], form=form, filed=filed,
                                      company=cid, run_id=run_id)
        return docs[accn]

    n_vals = 0
    for metric, by_end in data["series"].items():
        unit = METRICS[metric][2]
        mid = S.metric_id(db, metric, unit, ", ".join(METRICS[metric][0]))
        for end, qv in by_end.items():
            fy, fq = fiscal_quarter(end, data["fye"])
            pid = S.period_id(db, cid, fiscal_year=fy, fiscal_quarter=fq, period_start=qv.start,
                              period_end=end, run_id=run_id)
            did = doc(qv.accn, qv.form, qv.filed)
            db.execute("DELETE FROM company_metric_series WHERE company_id = ? AND metric_id = ? AND period_id = ?",
                       (cid, mid, pid))
            from core.provenance.database import new_id
            db.execute("INSERT INTO company_metric_series (series_id, company_id, metric_id, period_id, as_of_date, "
                       "value, value_text, source_document_id, run_id) VALUES (?,?,?,?,?,?,?,?,?)",
                       (new_id(), cid, mid, pid, end, qv.value,
                        f"{qv.tag}{' (derived from year-to-date)' if qv.derived else ''}", did, run_id))
            n_vals += 1
            if metric in ("shares_basic_wtd", "shares_diluted_wtd"):
                _snapshot(db, cid, end, metric.replace("shares_", ""), qv.value, did, run_id)
    for c in data["cover"]:
        _snapshot(db, cid, c["end"], "cover", c["value"], doc(c["accn"], c["form"], c["filed"]), run_id)
    db.commit()
    return {"company_id": cid, "values": n_vals, "cover_points": len(data["cover"]), "filings": len(docs)}


def _snapshot(db, cid, as_of, count_type, value, did, run_id):
    from core.provenance.database import new_id, upsert
    upsert(db, "share_count_snapshot", {
        "snapshot_id": new_id(), "company_id": cid, "as_of_date": as_of, "count_type": count_type,
        "share_count": value, "source_document_id": did, "run_id": run_id,
    }, conflict_columns=["company_id", "as_of_date", "count_type"],
        update_columns=["share_count", "source_document_id", "run_id"])


def store_instance_cover(db, ticker: str, ad: dict) -> str:
    """Store the cover-page count read from the latest filing's instance (see
    edgar_antidilutive.parse_cover_shares) when companyfacts doesn't have it."""
    from core.provenance.database import RunContext
    from research.dilution import store as S
    cov = ad.get("cover") or {}
    row = db.execute("SELECT c.company_id, c.cik FROM company c WHERE c.ticker = ?", (ticker.upper(),)).fetchone()
    if not cov or not row:
        return "skipped"
    have = db.execute("SELECT 1 FROM share_count_snapshot WHERE company_id = ? AND count_type = 'cover' "
                      "AND as_of_date = ?", (row[0], cov["as_of"])).fetchone()
    if have:
        return f"already stored ({cov['as_of']})"
    with RunContext(db, "instance_cover", {"ticker": ticker.upper()}) as run:
        did = S.filing_doc(db, accession=ad["accession"], cik=row[1], form=ad["form"], filed=ad["filed"],
                           company=row[0], run_id=run.run_id, url=ad.get("url", ""))
        _snapshot(db, row[0], cov["as_of"], "cover", cov["shares"], did, run.run_id)
        db.commit()
    return f"added {cov['shares'] / 1e6:,.1f}M as of {cov['as_of']} from the instance ({cov['n_classes']} class(es))"


def load(ticker: str, db=None) -> dict:
    from core.provenance.database import RunContext, init_db
    db = db or init_db()
    data = fetch(ticker)
    with RunContext(db, "xbrl_facts", {"ticker": ticker.upper()}) as run:
        return store(db, data, run.run_id)


if __name__ == "__main__":
    for t in sys.argv[1:]:
        print(t, load(t))
