"""
Lookup-or-create helpers over workbench.db for the dilution module.

`core.provenance.database.upsert` returns the id it was handed even when the row
already existed, so entity lookups (company, period, metric, filing) go through
these helpers, which return the id actually stored.
"""

from __future__ import annotations

import json
import sqlite3

from core.provenance.database import new_id, now_iso


def company_id(db: sqlite3.Connection, *, cik: str, ticker: str, name: str = "",
               fiscal_year_end: str | None = None) -> str:
    cik = cik.zfill(10)
    row = db.execute("SELECT company_id FROM company WHERE cik = ?", (cik,)).fetchone() \
        or db.execute("SELECT company_id FROM company WHERE ticker = ?", (ticker.upper(),)).fetchone()
    if row:
        db.execute("UPDATE company SET cik = COALESCE(cik, ?), fiscal_year_end = COALESCE(?, fiscal_year_end), "
                   "name = CASE WHEN ? != '' THEN ? ELSE name END WHERE company_id = ?",
                   (cik, fiscal_year_end, name, name, row[0]))
        return row[0]
    cid = new_id()
    db.execute("INSERT INTO company (company_id, name, ticker, cik, fiscal_year_end) VALUES (?,?,?,?,?)",
               (cid, name or ticker.upper(), ticker.upper(), cik, fiscal_year_end))
    return cid


def filing_doc(db: sqlite3.Connection, *, accession: str, cik: str, form: str, filed: str,
               company: str, run_id: str, url: str = "", meta: dict | None = None) -> str:
    """One source_document per SEC filing, keyed by accession."""
    row = db.execute("SELECT document_id FROM source_document WHERE source_type = 'sec_filing' "
                     "AND source_locator = ?", (accession,)).fetchone()
    summary = json.dumps({"form": form, "cik": cik, "url": url, **(meta or {})})
    if row:
        db.execute("UPDATE source_document SET content_summary = ?, source_published_at = ? "
                   "WHERE document_id = ?", (summary, filed, row[0]))
        return row[0]
    did = new_id()
    db.execute("INSERT INTO source_document (document_id, source_type, source_name, source_locator, "
               "source_published_at, fetched_at, content_summary, company_id, run_id) "
               "VALUES (?,?,?,?,?,?,?,?,?)",
               (did, "sec_filing", form, accession, filed, now_iso(), summary, company, run_id))
    return did


def period_id(db: sqlite3.Connection, company: str, *, fiscal_year: int, fiscal_quarter: int,
              period_start: str | None, period_end: str, run_id: str) -> str:
    row = db.execute("SELECT period_id FROM reporting_period WHERE company_id = ? AND period_type = 'Q' "
                     "AND fiscal_year = ? AND fiscal_quarter = ?",
                     (company, fiscal_year, fiscal_quarter)).fetchone()
    if row:
        db.execute("UPDATE reporting_period SET period_end = ?, period_start = COALESCE(?, period_start), "
                   "updated_by_run = ? WHERE period_id = ?", (period_end, period_start, run_id, row[0]))
        return row[0]
    pid = new_id()
    db.execute("INSERT INTO reporting_period (period_id, company_id, period_type, fiscal_year, "
               "fiscal_quarter, period_start, period_end, updated_by_run) VALUES (?,?,?,?,?,?,?,?)",
               (pid, company, "Q", fiscal_year, fiscal_quarter, period_start, period_end, run_id))
    return pid


_metric_cache: dict[tuple[int, str], str] = {}


def metric_id(db: sqlite3.Connection, name: str, unit: str, description: str = "") -> str:
    key = (id(db), name)
    if key in _metric_cache:
        return _metric_cache[key]
    row = db.execute("SELECT metric_id FROM metric_definition WHERE metric_name = ? AND metric_source = ?",
                     (name, "sec_xbrl")).fetchone()
    if row:
        mid = row[0]
    else:
        mid = new_id()
        db.execute("INSERT INTO metric_definition (metric_id, metric_name, metric_source, unit, frequency, "
                   "description) VALUES (?,?,?,?,?,?)", (mid, name, "sec_xbrl", unit, "Q", description))
    _metric_cache[key] = mid
    return mid
