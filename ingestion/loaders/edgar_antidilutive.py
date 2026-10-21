"""
Antidilutive securities table from the EPS footnote, by security type (no LLM).

companyfacts drops XBRL dimensions, so the by-type breakdown is read from the
filing's own XBRL instance (the *_htm.xml extracted from inline XBRL):
us-gaap:AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount,
split by members of the antidilutive-securities axis. Falls back to the
rendered R##.htm table (FilingSummary.xml) when no instance is published.

The result is the reconciliation target for Phase 2's instrument extraction.

    python -m ingestion.loaders.edgar_antidilutive EOSE
"""

from __future__ import annotations

import html as htmlmod
import re
import sys
import xml.etree.ElementTree as ET

from ingestion.loaders._edgar_utils import resolve_cik, safe_xml_fromstring, sec_get
from ingestion.loaders.edgar_filing_index import all_filings

CONCEPT = "AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount"
AXIS_HINT = "Antidilutive"     # standard axis: ...ByAntidilutiveSecuritiesAxis; match loosely

# member-name pattern -> category used to reconcile against extracted instruments
CATEGORIES = [
    ("warrant", r"warrant"),
    ("convertible_preferred", r"preferred"),
    ("prepaid_forward", r"forward|cappedcall|collar"),         # before notes: "...ConvertibleNotesForward"
    ("convertible_note", r"convertible|notes?\b|debt|debenture"),
    ("rsu_psu", r"restricted|rsu|psu|performance|stockunit|unvested"),
    ("option", r"option|espp|employeestockpurchase"),
    ("stock_comp", r"stockcompensation|equityincentive|sharebased|equityaward"),  # options + RSUs, unsplit
    ("earnout", r"earnout|contingent"),
]


def categorize(member: str) -> str:
    m = re.sub(r"[^a-z]", "", member.split(" [")[0].split(":")[-1].lower().removesuffix("member"))
    for cat, pat in CATEGORIES:
        if re.search(pat, m):
            return cat
    return "other"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_instance(xml_text: str) -> dict:
    """{period_end: {member: shares}} for the antidilutive concept. Pure, tested."""
    root = safe_xml_fromstring(xml_text)
    contexts: dict[str, tuple[str, str | None, str | None]] = {}
    for ctx in root.iter():
        if _local(ctx.tag) != "context":
            continue
        start = end = None
        member = None
        other: list[str] = []                       # e.g. a share-class axis next to the antidilutive one
        for el in ctx.iter():
            name = _local(el.tag)
            if name in ("endDate", "instant"):
                end = (el.text or "").strip()
            elif name == "startDate":
                start = (el.text or "").strip()
            elif name in ("explicitMember", "typedMember"):
                if AXIS_HINT in (el.get("dimension") or ""):
                    member = (el.text or "").strip()
                else:
                    other.append("".join(el.itertext()).strip().split(":")[-1])
        if end and (member or not other):
            label = member or "Total"
            if member and other:
                label = f"{member} [{', '.join(other)}]"
            contexts[ctx.get("id")] = (end, start, label)
    out: dict[str, dict[str, float]] = {}
    spans: dict[str, int] = {}
    for el in root.iter():
        if _local(el.tag) != CONCEPT or el.get("contextRef") not in contexts:
            continue
        end, start, member = contexts[el.get("contextRef")]
        try:
            val = float((el.text or "").strip())
        except ValueError:
            continue
        span = 0
        if start:
            from datetime import date
            span = (date.fromisoformat(end) - date.fromisoformat(start)).days
        key = f"{end}|{span}"
        out.setdefault(key, {})[member] = val
        spans[key] = span
    # one table per period end: prefer the shortest duration (the quarter)
    best: dict[str, dict[str, float]] = {}
    for key in sorted(out, key=lambda k: spans[k]):
        end = key.split("|")[0]
        best.setdefault(end, out[key])
    return best


def parse_cover_shares(xml_text: str) -> dict | None:
    """dei:EntityCommonStockSharesOutstanding from the instance, summed across share-class
    members. companyfacts omits it when the filer tags it with a class dimension."""
    root = safe_xml_fromstring(xml_text)
    ctx_end: dict[str, tuple[str, bool]] = {}
    for ctx in root.iter():
        if _local(ctx.tag) != "context":
            continue
        end, dims = None, False
        for el in ctx.iter():
            name = _local(el.tag)
            if name in ("instant", "endDate"):
                end = (el.text or "").strip()
            elif name in ("explicitMember", "typedMember"):
                dims = True
        if end:
            ctx_end[ctx.get("id") or ""] = (end, dims)
    undim, dim = {}, {}
    for el in root.iter():
        if _local(el.tag) != "EntityCommonStockSharesOutstanding":
            continue
        end, has_dims = ctx_end.get(el.get("contextRef") or "", (None, False))
        try:
            val = float((el.text or "").strip())
        except ValueError:
            continue
        if end:
            (dim if has_dims else undim).setdefault(end, []).append(val)
    src = undim or dim
    if not src:
        return None
    end = max(src)
    return {"as_of": end, "shares": sum(src[end]), "n_classes": len(src[end])}


def _instance_url(folder: str) -> str | None:
    idx = sec_get(f"{folder}/index.json").json()
    names = [i["name"] for i in (idx.get("directory") or {}).get("item") or []]
    for n in names:
        if n.endswith("_htm.xml"):
            return f"{folder}/{n}"
    for n in names:                                      # pre-inline-XBRL filings
        if n.endswith(".xml") and not n.startswith(("FilingSummary", "MetaLinks")) and "_" not in n[-9:-4] \
                and not re.search(r"_(cal|def|lab|pre)\.xml$", n):
            return f"{folder}/{n}"
    return None


def parse_r_page(html: str) -> dict[str, float]:
    """Fallback: label -> first number in each row of the rendered antidilutive table."""
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = [htmlmod.unescape(re.sub(r"<[^>]+>", " ", c)).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
        if len(cells) < 2 or not cells[0]:
            continue
        for c in cells[1:]:
            num = re.sub(r"[,$\s]", "", c)
            if re.fullmatch(r"\(?\d+(\.\d+)?\)?", num):
                out[cells[0]] = float(num.strip("()"))
                break
    return out


def _r_page_fallback(folder: str) -> dict[str, float]:
    summary = sec_get(f"{folder}/FilingSummary.xml", accept="application/xml").text
    for short, fn in re.findall(r"<Report[^>]*>.*?<ShortName>([^<]+)</ShortName>.*?<HtmlFileName>([^<]+\.htm)"
                                r"</HtmlFileName>", summary, re.S):
        if re.search(r"anti-?dilutive", short, re.I):
            table = parse_r_page(sec_get(f"{folder}/{fn}", accept="text/html").text)
            if table:
                return table
    return {}


def fetch_antidilutive(ticker: str, *, filing: dict | None = None) -> dict:
    """The antidilutive table from the latest 10-K/10-Q (or `filing`)."""
    cik = resolve_cik(ticker)
    if not cik:
        raise ValueError(f"{ticker}: no SEC CIK")
    if filing is None:
        filing = next((r for r in all_filings(cik, since="2015-01-01")
                       if r["form"] in ("10-K", "10-Q", "10-K/A", "10-Q/A")), None)
    if not filing:
        return {"ticker": ticker.upper(), "rows": [], "error": "no 10-K/10-Q"}
    source, by_member, period_end, cover = "instance", {}, None, None
    inst = _instance_url(filing["folder"])
    if inst:
        text = sec_get(inst, accept="application/xml").text
        tables = parse_instance(text)
        if tables:
            period_end = max(tables)
            by_member = tables[period_end]
        cover = parse_cover_shares(text)
    if not by_member:
        source, by_member = "r_page", _r_page_fallback(filing["folder"])
    rows = [{"member": m, "category": "total" if m == "Total" else categorize(m), "shares": v}
            for m, v in sorted(by_member.items(), key=lambda kv: -kv[1])]
    by_cat: dict[str, float] = {}
    for r in rows:
        if r["category"] != "total":
            by_cat[r["category"]] = by_cat.get(r["category"], 0.0) + r["shares"]
    return {"ticker": ticker.upper(), "accession": filing["accessionNumber"], "form": filing["form"],
            "filed": filing["filingDate"], "url": filing["url"], "period_end": period_end,
            "source": source, "rows": rows, "by_category": by_cat, "cover": cover}


if __name__ == "__main__":
    import json
    for t in sys.argv[1:]:
        print(json.dumps(fetch_antidilutive(t), indent=1))
