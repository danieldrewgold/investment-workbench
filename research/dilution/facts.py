"""
Phase 1 read-back: the stored EDGAR facts for one ticker, as plain Python structures
the Phase 3 calculations consume. Every value keeps the accession it came from so
outputs can link to the source filing.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

ANTIDILUTIVE_CACHE = Path("data") / "dilution"


@dataclass
class Point:
    period_end: str
    fiscal_year: int
    fiscal_quarter: int
    value: float
    accession: str
    note: str = ""                    # tag used; "(derived from year-to-date)" when differenced


@dataclass
class Facts:
    ticker: str
    company_id: str
    cik: str
    name: str
    fiscal_year_end: str | None
    series: dict[str, list[Point]] = field(default_factory=dict)      # metric -> oldest..newest
    cover: list[dict] = field(default_factory=list)                   # [{as_of, shares, accession}]
    antidilutive: dict | None = None

    def last(self, metric: str, n: int = 1) -> list[Point]:
        return (self.series.get(metric) or [])[-n:]

    def latest_cover(self) -> dict | None:
        return self.cover[-1] if self.cover else None


def _company(db: sqlite3.Connection, ticker: str):
    return db.execute("SELECT company_id, cik, name, fiscal_year_end FROM company WHERE ticker = ?",
                      (ticker.upper(),)).fetchone()


def load_facts(ticker: str, db: sqlite3.Connection | None = None) -> Facts | None:
    from core.provenance.database import init_db
    db = db or init_db()
    row = _company(db, ticker)
    if not row:
        return None
    cid, cik, name, fye = row
    f = Facts(ticker.upper(), cid, cik or "", name or "", fye)
    q = """SELECT m.metric_name, p.period_end, p.fiscal_year, p.fiscal_quarter, s.value, d.source_locator,
                  COALESCE(s.value_text, '')
           FROM company_metric_series s
           JOIN metric_definition m USING (metric_id)
           JOIN reporting_period p USING (period_id)
           LEFT JOIN source_document d ON d.document_id = s.source_document_id
           WHERE s.company_id = ? AND m.metric_source = 'sec_xbrl'
           ORDER BY p.period_end"""
    for metric, end, fy, fq, val, accn, note in db.execute(q, (cid,)):
        f.series.setdefault(metric, []).append(Point(end, fy, fq, val, accn or "", note))
    for as_of, shares, accn in db.execute(
            """SELECT c.as_of_date, c.share_count, d.source_locator FROM share_count_snapshot c
               LEFT JOIN source_document d ON d.document_id = c.source_document_id
               WHERE c.company_id = ? AND c.count_type = 'cover' ORDER BY c.as_of_date""", (cid,)):
        f.cover.append({"as_of": as_of, "shares": shares, "accession": accn or ""})
    p = ANTIDILUTIVE_CACHE / f"{ticker.upper()}_antidilutive.json"
    if p.exists():
        f.antidilutive = json.loads(p.read_text(encoding="utf-8"))
    return f


def insider_lines(ticker: str, db: sqlite3.Connection | None = None) -> list[dict]:
    from core.provenance.database import init_db
    db = db or init_db()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("""SELECT t.* FROM insider_transaction t JOIN company c USING (company_id)
                             WHERE c.ticker = ? ORDER BY t.transaction_date, t.accession, t.line_no""",
                          (ticker.upper(),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        db.row_factory = None


def save_antidilutive(ticker: str, table: dict) -> Path:
    ANTIDILUTIVE_CACHE.mkdir(parents=True, exist_ok=True)
    p = ANTIDILUTIVE_CACHE / f"{ticker.upper()}_antidilutive.json"
    p.write_text(json.dumps(table, indent=1), encoding="utf-8")
    return p
