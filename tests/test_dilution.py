"""
Tests for the dilution & alignment module. Synthetic data and fixture XMLs only,
so the suite runs offline and never calls a paid API.

Phase 1: year-to-date -> quarter conversion, tag merging, fiscal quarters, cover
shares across classes, the antidilutive instance parser, Form 4 line parsing
(F / sell-to-cover / 10b5-1 / discretionary / P fixtures), the DTD guard, and the
insider_transaction migration.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from ingestion.loaders import edgar_antidilutive as AD
from ingestion.loaders import edgar_xbrl_facts as X
from ingestion.loaders._edgar_utils import safe_xml_fromstring
from ingestion.loaders.edgar_form4_loader import _plan_adoption_date, parse_form4_lines

FIX = Path(__file__).parent / "fixtures" / "form4"


def _fact(start, end, val, filed="2026-01-01", accn="A1", form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "accn": accn, "form": form}


# ── Phase 1: XBRL facts ─────────────────────────────────────────────

def test_quarterize_ytd_to_quarters_and_q4():
    facts = [
        _fact("2025-01-01", "2025-03-31", -100, accn="Q1"),
        _fact("2025-01-01", "2025-06-30", -250, accn="Q2"),
        _fact("2025-01-01", "2025-09-30", -330, accn="Q3"),
        _fact("2025-01-01", "2025-12-31", -500, accn="K", form="10-K"),
    ]
    q = X.quarterize(facts, "flow", "ocf")
    assert [q[e].value for e in sorted(q)] == [-100, -150, -80, -170]
    assert not q["2025-03-31"].derived and q["2025-12-31"].derived
    assert q["2025-12-31"].accn == "K"                       # derived quarter cites its own year-to-date filing


def test_quarterize_reported_quarter_beats_derivation_and_latest_filed_wins():
    facts = [
        _fact("2025-04-01", "2025-06-30", 40, filed="2025-08-01", accn="orig"),
        _fact("2025-04-01", "2025-06-30", 45, filed="2026-08-01", accn="restated"),
        _fact("2025-01-01", "2025-03-31", 30),
        _fact("2025-01-01", "2025-06-30", 999),              # inconsistent YTD must not override a reported quarter
    ]
    q = X.quarterize(facts, "flow")
    assert q["2025-06-30"].value == 45 and q["2025-06-30"].accn == "restated"


def test_quarterize_16_week_q4_and_no_shares_differencing():
    # AutoZone-style 12/12/12/16-week year: Q4 spans 112 days
    facts = [_fact("2025-09-01", "2025-11-22", 10), _fact("2025-09-01", "2026-02-14", 21),
             _fact("2025-09-01", "2026-05-09", 33), _fact("2025-09-01", "2026-08-29", 50, form="10-K")]
    q = X.quarterize(facts, "flow")
    assert round(q["2026-08-29"].value) == 17
    shares = X.quarterize([_fact("2025-01-01", "2025-12-31", 1000, form="10-K"),
                           _fact("2025-07-01", "2025-09-30", 990)], "shares_flow")
    assert list(shares) == ["2025-09-30"]                    # weighted averages are never differenced


def test_merge_tags_period_by_period():
    a = X.quarterize([_fact("2024-01-01", "2024-03-31", 1)], "flow", "Revenues")
    b = X.quarterize([_fact("2024-01-01", "2024-03-31", 2), _fact("2025-01-01", "2025-03-31", 3)], "flow", "RevFromContract")
    m = X.merge_tags([b, a])
    assert m["2024-03-31"].tag == "RevFromContract" and m["2025-03-31"].value == 3


def test_fiscal_quarter():
    assert X.fiscal_quarter("2026-03-31", "1231") == (2026, 1)
    assert X.fiscal_quarter("2026-12-31", "1231") == (2026, 4)
    assert X.fiscal_quarter("2026-09-30", "0630") == (2027, 1)       # MSFT-style June year end
    assert X.fiscal_quarter("2027-03-31", "0630") == (2027, 3)
    assert X.fiscal_quarter("2025-11-22", "0829") == (2026, 1)       # 52/53-week, quarter ends early in month
    assert X.fiscal_quarter("2026-08-29", "0829") == (2026, 4)


def test_cover_shares_sum_classes():
    dei = {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        {"end": "2026-02-01", "val": 100, "accn": "A", "filed": "2026-02-05", "form": "10-K"},
        {"end": "2026-02-01", "val": 20, "accn": "A", "filed": "2026-02-05", "form": "10-K"},
        {"end": "2026-05-01", "val": 125, "accn": "B", "filed": "2026-05-05", "form": "10-Q"}]}}}
    c = X.cover_shares(dei)
    assert [(r["value"], r["n_classes"]) for r in c] == [(120, 2), (125, 1)]


# ── Phase 1: antidilutive table + instance cover ────────────────────

INSTANCE = """<?xml version="1.0"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://fasb.org/us-gaap/2025"
      xmlns:dei="http://xbrl.sec.gov/dei/2025" xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
  <context id="q"><entity><identifier scheme="x">1</identifier></entity>
    <period><startDate>2026-04-01</startDate><endDate>2026-06-30</endDate></period></context>
  <context id="ytd-w"><entity><identifier scheme="x">1</identifier><segment>
    <xbrldi:explicitMember dimension="us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareByAntidilutiveSecuritiesAxis">us-gaap:WarrantMember</xbrldi:explicitMember></segment></entity>
    <period><startDate>2026-01-01</startDate><endDate>2026-06-30</endDate></period></context>
  <context id="q-w"><entity><identifier scheme="x">1</identifier><segment>
    <xbrldi:explicitMember dimension="us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareByAntidilutiveSecuritiesAxis">us-gaap:WarrantMember</xbrldi:explicitMember></segment></entity>
    <period><startDate>2026-04-01</startDate><endDate>2026-06-30</endDate></period></context>
  <context id="q-pref-a"><entity><identifier scheme="x">1</identifier><segment>
    <xbrldi:explicitMember dimension="us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareByAntidilutiveSecuritiesAxis">us-gaap:SeriesBPreferredStockMember</xbrldi:explicitMember>
    <xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">fx:SeriesB1Member</xbrldi:explicitMember></segment></entity>
    <period><startDate>2026-04-01</startDate><endDate>2026-06-30</endDate></period></context>
  <context id="cov-a"><entity><identifier scheme="x">1</identifier><segment>
    <xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassAMember</xbrldi:explicitMember></segment></entity>
    <period><instant>2026-08-01</instant></period></context>
  <context id="cov-b"><entity><identifier scheme="x">1</identifier><segment>
    <xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassBMember</xbrldi:explicitMember></segment></entity>
    <period><instant>2026-08-01</instant></period></context>
  <us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount contextRef="ytd-w" unitRef="shares">7000</us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount>
  <us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount contextRef="q-w" unitRef="shares">7100</us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount>
  <us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount contextRef="q-pref-a" unitRef="shares">3000</us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount>
  <us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount contextRef="q" unitRef="shares">10100</us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount>
  <dei:EntityCommonStockSharesOutstanding contextRef="cov-a" unitRef="shares">900</dei:EntityCommonStockSharesOutstanding>
  <dei:EntityCommonStockSharesOutstanding contextRef="cov-b" unitRef="shares">100</dei:EntityCommonStockSharesOutstanding>
</xbrl>"""


def test_antidilutive_instance_parse():
    t = AD.parse_instance(INSTANCE)
    table = t["2026-06-30"]
    assert table["us-gaap:WarrantMember"] == 7100            # the quarter beats the year-to-date context
    assert table["Total"] == 10100
    pref = [k for k in table if "SeriesBPreferred" in k][0]
    assert "SeriesB1Member" in pref and AD.categorize(pref) == "convertible_preferred"


def test_antidilutive_categories():
    assert AD.categorize("us-gaap:ConvertibleDebtSecuritiesMember") == "convertible_note"
    assert AD.categorize("rklb:SharesUnderlyingOurCollaredForwardTransactionsMember") == "prepaid_forward"
    assert AD.categorize("iren:CappedCallAndPrepaidForwardContractsMember") == "prepaid_forward"
    assert AD.categorize("us-gaap:RestrictedStockUnitsRSUMember") == "rsu_psu"
    assert AD.categorize("us-gaap:EmployeeStockOptionMember") == "option"
    assert AD.categorize("us-gaap:StockCompensationPlanMember") == "stock_comp"


def test_instance_cover_sums_classes():
    assert AD.parse_cover_shares(INSTANCE) == {"as_of": "2026-08-01", "shares": 1000.0, "n_classes": 2}


def test_xml_guard_rejects_dtd():
    try:
        safe_xml_fromstring('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
        assert False, "DTD accepted"
    except Exception as e:
        assert "not allowed" in str(e)


# ── Phase 1: Form 4 parsing ─────────────────────────────────────────

def _f4(name):
    return parse_form4_lines((FIX / name).read_text(encoding="utf-8"))


def test_form4_tax_withholding():
    p = _f4("f_tax_withholding.xml")
    ln = p["lines"][0]
    assert ln["transaction_code"] == "F" and ln["acquired_disposed"] == "D" and ln["shares"] == 12000
    assert "withheld" in ln["footnotes"] and ln["is_10b5_1"] == 0
    assert p["relationship"] == "Director; Officer: Chief Executive Officer"


def test_form4_sell_to_cover_keeps_footnote():
    ln = _f4("s_sell_to_cover.xml")["lines"][0]
    assert ln["transaction_code"] == "S" and "sold to cover tax withholding" in ln["footnotes"]
    assert ln["ownership_after"] == 480000


def test_form4_10b5_1_checkbox_and_adoption_date():
    ln = _f4("s_10b5_1.xml")["lines"][0]
    assert ln["is_10b5_1"] == 1 and ln["plan_adoption_date"] == "2025-11-14"
    assert "[F1]" in ln["footnotes"] and "[F2]" in ln["footnotes"]


def test_form4_discretionary_has_no_plan():
    ln = _f4("s_discretionary.xml")["lines"][0]
    assert ln["is_10b5_1"] == 0 and ln["footnotes"] == "" and ln["price"] == 14.0


def test_form4_purchase_and_derivative_line():
    p = _f4("p_open_market.xml")
    assert p["aff10b5One"] is None                           # pre-2023 forms have no checkbox
    nd, d = p["lines"]
    assert nd["transaction_code"] == "P" and nd["acquired_disposed"] == "A" and nd["is_10b5_1"] is None
    assert d["is_derivative"] and d["exercise_price"] == 8.0 and d["underlying_shares"] == 5000


def test_plan_adoption_date_formats():
    assert _plan_adoption_date("a Rule 10b5-1 plan adopted on March 3, 2025.") == "2025-03-03"
    assert _plan_adoption_date("trading plan adopted by the reporting person on 9/15/25") == "2025-09-15"
    assert _plan_adoption_date("a Rule 10b5-1 trading plan.") is None


# ── Phase 1: schema migration ───────────────────────────────────────

OLD_INSIDER = """CREATE TABLE insider_transaction (transaction_id TEXT PRIMARY KEY, company_id TEXT NOT NULL,
    insider_name TEXT NOT NULL, insider_title TEXT, transaction_date TEXT NOT NULL, transaction_code TEXT NOT NULL,
    transaction_type TEXT, shares REAL NOT NULL, price REAL, value REAL, ownership_after REAL,
    source_document_id TEXT, run_id TEXT, UNIQUE(company_id, insider_name, transaction_date, transaction_code, shares))"""


def test_migration_drops_empty_and_keeps_populated_insider_table():
    import tempfile
    from core.provenance.database import init_db
    with tempfile.TemporaryDirectory() as d:
        for populated in (False, True):
            path = Path(d) / f"db_{populated}.db"
            con = sqlite3.connect(path)
            con.execute(OLD_INSIDER)
            if populated:
                con.execute("INSERT INTO insider_transaction (transaction_id, company_id, insider_name, "
                            "transaction_date, transaction_code, shares) VALUES ('t','c','n','2020-01-01','S',1)")
            con.commit()
            con.close()
            db = init_db(path)
            cols = {r[1] for r in db.execute("PRAGMA table_info(insider_transaction)")}
            assert {"accession", "line_no", "footnotes", "is_10b5_1"} <= cols
            legacy = db.execute("SELECT name FROM sqlite_master WHERE name='insider_transaction_legacy'").fetchone()
            assert bool(legacy) == populated
            assert db.execute("SELECT COUNT(*) FROM dilutive_instruments").fetchone()[0] == 0
            db.close()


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
