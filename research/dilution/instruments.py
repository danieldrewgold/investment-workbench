"""
Phase 2: extract every potentially dilutive instrument from filings (paid, Opus 5.5).

What goes to the model is chosen in code (no LLM):
  - the debt / equity / warrant / preferred / stock-comp / EPS / subsequent-events notes
    of the latest 10-K or 10-Q, found by note-heading regex
  - capital-raising filings since then: 8-K Items 1.01 / 2.03 / 3.02 (the deal summary)
    and 424B supplements (the offering summary)
Each document is one structured-output call; the result is cached by accession +
section + prompt version, so no filing is ever processed twice.

Rules the prompt enforces and code re-checks:
  - never infer a term: unstated terms are null and listed in null_flags
  - every instrument carries a verbatim snippet; code verifies the snippet occurs in
    the source text and halves the confidence (and flags it) when it does not
  - lifecycle: exchanges / repurchases / conversions retire the old row (status +
    superseded_by) instead of adding a duplicate; `verified` is only ever set by hand

Runs in full research runs (DAG step `dilution_instruments`). Free mode (filing
watcher, refresh_data) skips it before any request is made.
"""

from __future__ import annotations

import hashlib
import html as htmlmod
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

PROMPT_VERSION = "inst-v1"
EXTRACT_CACHE = Path("data") / "dilution" / "extract"
MAX_SECTION_CHARS = 120_000          # per call (~30K tokens)
MAX_SINCE_FILINGS = 8                # 8-Ks / 424Bs after the latest periodic report, newest kept
DEFAULT_BUDGET_USD = 6.0             # per ticker per run; estimated before each call
PRICE_IN, PRICE_OUT = 4.0, 20.0      # Opus 5.5, $ per million tokens

INSTRUMENT_TYPES = ["convertible_note", "convertible_preferred", "warrant", "option", "rsu_psu",
                    "atm_program", "equity_line", "prepaid_forward", "earnout",
                    "acquisition_stock_consideration"]
SETTLEMENTS = ["physical", "cash", "net_share", "issuer_election"]
TOXIC = ["price_reset", "variable_price_conversion", "full_ratchet", "weighted_average_ratchet",
         "make_whole_shares", "pik_in_shares", "other"]
STATUSES = ["outstanding", "exchanged", "repurchased", "converted", "expired"]

NOTE_KEYWORDS = re.compile(
    r"debt|borrowing|notes? payable|convertible|credit (facility|agreement)|loan|warrant|preferred|"
    r"stockholders|shareholders|equity|capital stock|share capital|stock[- ]based|share[- ]based|"
    r"compensation plan|incentive|earnings per share|(net )?(loss|income) per share|derivative|"
    r"subsequent event|business combination|acquisition|at[- ]the[- ]market|forward", re.I)


# --------------------------------------------------------------------------
# Section finding (no LLM)
# --------------------------------------------------------------------------

def decode(raw: bytes) -> str:
    """Filing bytes -> str. EDGAR documents are mostly UTF-8, older ones Windows-1252."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def html_to_lines(html: str) -> str:
    """HTML -> text that keeps block boundaries as newlines (headings stay on their own line)."""
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h\d|li|table)>", "\n", t)
    t = re.sub(r"(?i)</t[dh]>", " | ", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = htmlmod.unescape(t).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip(" |") for ln in t.split("\n")]
    return "\n".join(ln for ln in lines if ln)


_NOTE_NUM = re.compile(r"^(?:note\s+)?(\d{1,2})\s*[.:)]?\s*[-–—.:]?\s*([A-Za-z][^|]{3,110})$", re.I)
_NOTE_LETTER = re.compile(r"^note\s+([A-Z])\s*[-–—.:)]\s*([A-Za-z][^|]{3,110})$", re.I)


def _note_number(line: str) -> int | None:
    m = _NOTE_NUM.match(line)
    if m and not re.search(r"\d{3,}|%", m.group(2)):          # not a table row like "7.7 % (2)"
        return int(m.group(1))
    m = _NOTE_LETTER.match(line)
    if m:
        return ord(m.group(1).upper()) - 64                     # Note A, Note B, ...
    return None


def split_notes(text: str) -> list[tuple[str, str]]:
    """[(heading, body)] for the numbered notes to the financial statements. A heading
    is a short line like 'NOTE 9 — CONVERTIBLE NOTES' or '12. Stockholders' Equity'.
    Note numbers must increase, which drops table rows that merely start with a digit."""
    lines = text.split("\n")
    heads: list[tuple[int, int, str]] = []
    last = 0
    for i, ln in enumerate(lines):
        if len(ln) > 120:
            continue
        n = _note_number(ln)
        if n is None:
            continue
        if n == last + 1:                                    # notes are numbered 1, 2, 3...; skip stray matches
            heads.append((i, n, ln))
            last = n
    out = []
    for k, (i, _, head) in enumerate(heads):
        if k + 1 < len(heads):
            end = heads[k + 1][0]
        else:                                    # the last note ends where the next Item begins (MD&A)
            end = next((j for j in range(i + 1, len(lines))
                        if re.match(r"(?i)^item\s+\d+[a-z]?\.?\s", lines[j]) and len(lines[j]) < 160), len(lines))
        out.append((head, "\n".join(lines[i + 1:end])))
    return out


def pick_sections(text: str) -> list[tuple[str, str]]:
    """The notes worth sending, in filing order. Falls back to keyword windows when the
    note headings can't be found."""
    notes = split_notes(text)
    picked = [(h, b) for h, b in notes if NOTE_KEYWORDS.search(h)]
    if picked:
        return picked
    windows, seen = [], set()
    for m in re.finditer(r"(?i)convertible|warrant|preferred stock|at[- ]the[- ]market|antidilutive", text):
        start = max(0, m.start() - 3000) // 6000 * 6000
        if start not in seen:
            seen.add(start)
            windows.append((f"keyword window @{start}", text[start:start + 6000]))
    return windows[:20]


def offering_summary(text: str, limit: int = 40_000) -> str:
    """For a 424B: the summary of the offering / description of the securities."""
    m = re.search(r"(?im)^\s*(the offering|summary of the offering|description of (the )?(notes|warrants|"
                  r"preferred|securities|capital stock))\s*$", text)
    start = m.start() if m else 0
    return text[start:start + limit]


@dataclass
class Doc:
    accession: str
    form: str
    filed: str
    url: str
    section: str
    text: str

    @property
    def cache_path(self) -> Path:
        slug = re.sub(r"[^a-z0-9]+", "-", self.section.lower())[:60].strip("-") or "doc"
        h = hashlib.sha1(self.text.encode("utf-8", "ignore")).hexdigest()[:8]
        return EXTRACT_CACHE / f"{self.accession}_{slug}_{h}_{PROMPT_VERSION}.json"


def gather_documents(ticker: str) -> list[Doc]:
    """Latest 10-K/10-Q notes + capital filings since, oldest first (lifecycle order)."""
    from ingestion.loaders._edgar_utils import resolve_cik, sec_get
    from ingestion.loaders.edgar_filing_index import all_filings, is_capital_filing

    cik = resolve_cik(ticker)
    if not cik:
        return []
    filings = all_filings(cik, since="2018-01-01")
    periodic = next((r for r in filings if r["form"] in ("10-K", "10-Q", "10-K/A", "10-Q/A",
                                                         "20-F", "40-F")), None)
    docs: list[Doc] = []
    if periodic:
        text = html_to_lines(decode(sec_get(periodic["url"], accept="text/html").content))
        sections = pick_sections(text)
        batch, size, names = [], 0, []
        for head, body in sections:          # pack notes into calls of <= MAX_SECTION_CHARS
            chunk = f"### {head}\n{body}\n"
            if size + len(chunk) > MAX_SECTION_CHARS and batch:
                docs.append(Doc(periodic["accessionNumber"], periodic["form"], periodic["filingDate"],
                                periodic["url"], " + ".join(names), "".join(batch)))
                batch, size, names = [], 0, []
            batch.append(chunk[:MAX_SECTION_CHARS])
            size += min(len(chunk), MAX_SECTION_CHARS)
            names.append(head[:40])
        if batch:
            docs.append(Doc(periodic["accessionNumber"], periodic["form"], periodic["filingDate"],
                            periodic["url"], " + ".join(names), "".join(batch)))
    since = periodic["filingDate"] if periodic else "2024-01-01"
    later = [r for r in filings if r["filingDate"] >= since and is_capital_filing(r)
             and (r["form"].startswith(("8-K", "424B")))][:MAX_SINCE_FILINGS]
    for r in sorted(later, key=lambda r: r["filingDate"]):
        try:
            text = html_to_lines(decode(sec_get(r["url"], accept="text/html").content))
        except Exception:
            continue
        if r["form"].startswith("424B"):
            text, section = offering_summary(text), "offering summary"
        else:
            text, section = text[:MAX_SECTION_CHARS], f"8-K items {r.get('items') or ''}"
        docs.append(Doc(r["accessionNumber"], r["form"], r["filingDate"], r["url"], section, text))
    return docs


# --------------------------------------------------------------------------
# The model call (structured output)
# --------------------------------------------------------------------------

def _nullable(t: dict) -> dict:
    return {"anyOf": [t, {"type": "null"}]}


NUM, STR = {"type": "number"}, {"type": "string"}
INSTRUMENT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["instruments", "lifecycle_events"],
    "properties": {
        "instruments": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["instrument_type", "name", "issue_date", "maturity_date", "put_dates", "principal",
                         "coupon_pct", "pik_pct", "conversion_price", "conversion_rate_per_1000", "strike",
                         "shares_underlying", "settlement", "call_terms", "capped_call_strike", "capped_call_cap",
                         "ratio_schedule", "toxic_features", "remaining_capacity", "status", "as_of_date",
                         "snippet", "null_flags", "confidence"],
            "properties": {
                "instrument_type": {"type": "string", "enum": INSTRUMENT_TYPES},
                "name": STR,
                "issue_date": _nullable(STR),
                "maturity_date": _nullable(STR),
                "put_dates": {"type": "array", "items": STR},
                "principal": _nullable(NUM),
                "coupon_pct": _nullable(NUM),
                "pik_pct": _nullable(NUM),
                "conversion_price": _nullable(NUM),
                "conversion_rate_per_1000": _nullable(NUM),
                "strike": _nullable(NUM),
                "shares_underlying": _nullable(NUM),
                "settlement": _nullable({"type": "string", "enum": SETTLEMENTS}),
                "call_terms": _nullable({"type": "object", "additionalProperties": False,
                                         "required": ["price_test_pct", "callable_from", "description"],
                                         "properties": {"price_test_pct": _nullable(NUM),
                                                        "callable_from": _nullable(STR),
                                                        "description": STR}}),
                "capped_call_strike": _nullable(NUM),
                "capped_call_cap": _nullable(NUM),
                "ratio_schedule": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["price_low", "price_high", "ratio", "description"],
                    "properties": {"price_low": _nullable(NUM), "price_high": _nullable(NUM),
                                   "ratio": _nullable(NUM), "description": STR}}},
                "toxic_features": {"type": "array", "items": {"type": "string", "enum": TOXIC}},
                "remaining_capacity": _nullable(NUM),
                "status": {"type": "string", "enum": STATUSES},
                "as_of_date": _nullable(STR),
                "snippet": STR,
                "null_flags": {"type": "array", "items": STR},
                "confidence": NUM,
            }}},
        "lifecycle_events": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["instrument_name", "event", "date", "replaced_by_name", "snippet"],
            "properties": {
                "instrument_name": STR,
                "event": {"type": "string", "enum": ["exchanged", "repurchased", "converted", "expired", "redeemed"]},
                "date": _nullable(STR),
                "replaced_by_name": _nullable(STR),
                "snippet": STR}}},
    },
}

SYSTEM = """You extract potentially dilutive instruments from SEC filing text for an equity analyst.

Instrument types: convertible notes, convertible preferred, warrants, options, RSUs/PSUs, ATM programs, equity lines, prepaid forwards (incl. collared forwards), earnouts, and stock consideration owed in acquisitions. Capped calls are not instruments of their own: put their strike and cap on the convertible note they hedge.

Hard rules:
- Never infer. If the text does not state a term, set it to null and put the field name in null_flags. Do not compute a conversion price from a rate (or the reverse) unless the text states both; do not assume settlement method, coupon, or dates.
- Amounts in US dollars and share counts as plain numbers (expand "$600 million" to 600000000; "37.1 million shares" to 37100000). Dates as YYYY-MM-DD; if only a month or year is stated, use null and flag it.
- snippet: copy one short verbatim passage (under 400 characters) from the text that supports the instrument's key terms. Copy it exactly; do not paraphrase or join separate passages.
- One entry per distinct instrument or tranche (e.g. each warrant series with its own strike). Option and RSU pools may be one entry per plan with the outstanding count and weighted-average strike.
- status: "outstanding" unless the text says it was exchanged, repurchased, converted, or expired as of the filing. When the text describes such an event, also add a lifecycle_events entry (with replaced_by_name when one instrument was exchanged into another).
- as_of_date: the balance-sheet or event date the amounts are stated at, if stated.
- confidence: 0 to 1, how completely and unambiguously the text states this instrument's terms.
Return only instruments the text actually describes. An empty list is a valid answer."""


def _estimate_usd(chars: int) -> float:
    return chars / 4 / 1e6 * PRICE_IN + 6000 / 1e6 * PRICE_OUT


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[“”\"'’‘]", "", s or "")).strip().lower()


def verify_snippets(result: dict, source_text: str) -> dict:
    """Check each snippet occurs in the source; halve confidence and flag it when not."""
    src = _norm(source_text)
    for inst in result.get("instruments") or []:
        snip = _norm(inst.get("snippet", ""))
        ok = bool(snip) and (snip in src or snip[:120] in src)
        inst["snippet_verified"] = ok
        if not ok:
            inst["confidence"] = round(float(inst.get("confidence") or 0) * 0.5, 3)
            inst.setdefault("null_flags", []).append("snippet_not_found_in_source")
    return result


def extract_document(doc: Doc, *, call=None) -> tuple[dict, dict]:
    """(result, meta) for one document, from the cache or one model call. `call` is
    injectable for tests; it defaults to research.call.llm.call_json."""
    if doc.cache_path.exists():
        cached = json.loads(doc.cache_path.read_text(encoding="utf-8"))
        return cached["result"], {"cached": True, "usd": 0.0}
    if call is None:
        from research.call.llm import OPUS, call_json

        def call(system, user, **kw):
            return call_json(system, user, model=OPUS, effort="high", max_tokens=32000, **kw)
    user = (f"Filing: {doc.form} filed {doc.filed}, accession {doc.accession}\nSection: {doc.section}\n\n"
            f"<filing_text>\n{doc.text}\n</filing_text>")
    usage: dict = {}
    result = call(SYSTEM, user, json_schema=INSTRUMENT_SCHEMA, usage_out=usage)
    result = verify_snippets(result, doc.text)
    usd = (usage.get("input_tokens", 0) * PRICE_IN + usage.get("output_tokens", 0) * PRICE_OUT) / 1e6
    EXTRACT_CACHE.mkdir(parents=True, exist_ok=True)
    doc.cache_path.write_text(json.dumps({"result": result, "usage": usage, "usd": round(usd, 4),
                                          "accession": doc.accession, "section": doc.section,
                                          "prompt_version": PROMPT_VERSION}, indent=1), encoding="utf-8")
    return result, {"cached": False, "usd": usd}


# --------------------------------------------------------------------------
# Persistence + lifecycle
# --------------------------------------------------------------------------

def instrument_key(inst: dict) -> str:
    name = re.sub(r"[^a-z0-9]+", " ", (inst.get("name") or "").lower())
    name = re.sub(r"\b(the|company s|companys|our)\b", " ", name)
    name = " ".join(name.split())
    return f"{inst.get('instrument_type')}|{name}|{inst.get('issue_date') or ''}"


def _name_match(a: str, b: str) -> bool:
    ta = set(re.sub(r"[^a-z0-9%.]+", " ", a.lower()).split()) - {"the", "of", "and", "company"}
    tb = set(re.sub(r"[^a-z0-9%.]+", " ", b.lower()).split()) - {"the", "of", "and", "company"}
    return bool(ta and tb) and len(ta & tb) / min(len(ta), len(tb)) >= 0.75


@dataclass
class ExtractionRun:
    ticker: str
    documents: int = 0
    calls: int = 0
    cached: int = 0
    usd: float = 0.0
    instruments: int = 0
    retired: int = 0
    skipped: list[str] = field(default_factory=list)


def store_result(db, company_id: str, doc: Doc, result: dict, run_id: str) -> tuple[int, int]:
    """Upsert instruments, then apply lifecycle events. Returns (upserted, retired)."""
    from core.provenance.database import new_id, now_iso, upsert
    n = 0
    for inst in result.get("instruments") or []:
        key = instrument_key(inst)
        upsert(db, "dilutive_instruments", {
            "instrument_id": new_id(), "company_id": company_id, "instrument_key": key,
            "instrument_type": inst["instrument_type"], "name": inst["name"],
            "issue_date": inst.get("issue_date"), "maturity_date": inst.get("maturity_date"),
            "put_dates": json.dumps(inst.get("put_dates") or []),
            "principal": inst.get("principal"), "coupon_pct": inst.get("coupon_pct"),
            "pik_pct": inst.get("pik_pct"), "conversion_price": inst.get("conversion_price"),
            "conversion_rate_per_1000": inst.get("conversion_rate_per_1000"), "strike": inst.get("strike"),
            "shares_underlying": inst.get("shares_underlying"), "settlement": inst.get("settlement"),
            "call_terms": json.dumps(inst.get("call_terms")) if inst.get("call_terms") else None,
            "capped_call_strike": inst.get("capped_call_strike"), "capped_call_cap": inst.get("capped_call_cap"),
            "ratio_schedule": json.dumps(inst.get("ratio_schedule") or []),
            "toxic_features": json.dumps(inst.get("toxic_features") or []),
            "remaining_capacity": inst.get("remaining_capacity"), "status": inst.get("status") or "outstanding",
            "as_of_date": inst.get("as_of_date"), "source_accession": doc.accession,
            "source_section": doc.section, "source_snippet": inst.get("snippet"),
            "confidence": inst.get("confidence"), "null_flags": json.dumps(inst.get("null_flags") or []),
            "run_id": run_id, "updated_at": now_iso(),
        }, conflict_columns=["company_id", "instrument_key"],
            update_columns=["maturity_date", "put_dates", "principal", "coupon_pct", "pik_pct",
                            "conversion_price", "conversion_rate_per_1000", "strike", "shares_underlying",
                            "settlement", "call_terms", "capped_call_strike", "capped_call_cap",
                            "ratio_schedule", "toxic_features", "remaining_capacity", "status",
                            "as_of_date", "source_accession", "source_section", "source_snippet",
                            "confidence", "null_flags", "run_id", "updated_at"])
        n += 1
    retired = 0
    rows = db.execute("SELECT instrument_id, name, status FROM dilutive_instruments WHERE company_id = ?",
                      (company_id,)).fetchall()
    for ev in result.get("lifecycle_events") or []:
        old = next((r for r in rows if _name_match(r[1], ev["instrument_name"])), None)
        if not old or old[2] != "outstanding":
            continue
        new = next((r for r in rows if ev.get("replaced_by_name") and r[0] != old[0]
                    and _name_match(r[1], ev["replaced_by_name"])), None)
        status = {"redeemed": "repurchased"}.get(ev["event"], ev["event"])
        db.execute("UPDATE dilutive_instruments SET status = ?, superseded_by = ?, updated_at = ? "
                   "WHERE instrument_id = ?", (status, new[0] if new else None, now_iso(), old[0]))
        retired += 1
    return n, retired


def run_extraction(ticker: str, db=None, *, budget_usd: float = DEFAULT_BUDGET_USD,
                   call=None, docs: list[Doc] | None = None) -> dict:
    """Extract and store instruments for one ticker. Skips (no request at all) in free mode."""
    from core import free_mode
    from core.provenance.database import RunContext, init_db
    run = ExtractionRun(ticker.upper())
    if free_mode.is_enabled() and call is None:
        run.skipped.append("free mode: paid extraction not run")
        return run.__dict__
    db = db or init_db()
    row = db.execute("SELECT company_id FROM company WHERE ticker = ?", (ticker.upper(),)).fetchone()
    if not row:
        run.skipped.append("no company row: run Phase 1 (dilution step) first")
        return run.__dict__
    docs = gather_documents(ticker) if docs is None else docs
    run.documents = len(docs)
    with RunContext(db, "dilution_instruments", {"ticker": ticker.upper(), "prompt": PROMPT_VERSION}) as rc:
        for doc in docs:
            if not doc.cache_path.exists():
                est = _estimate_usd(len(doc.text))
                if run.usd + est > budget_usd:
                    run.skipped.append(f"{doc.form} {doc.accession} {doc.section[:40]}: over the "
                                       f"${budget_usd:.2f} budget (est ${est:.2f})")
                    continue
            try:
                result, meta = extract_document(doc, call=call)
            except Exception as e:
                run.skipped.append(f"{doc.form} {doc.accession}: {type(e).__name__}: {str(e)[:120]}")
                continue
            run.calls += 0 if meta["cached"] else 1
            run.cached += 1 if meta["cached"] else 0
            run.usd += meta["usd"]
            n, r = store_result(db, row[0], doc, result, rc.run_id)
            run.instruments += n
            run.retired += r
        db.commit()
    run.usd = round(run.usd, 4)
    return run.__dict__


def load_instruments(ticker: str, db=None, *, include_retired: bool = False) -> list[dict]:
    from core.provenance.database import init_db
    import sqlite3
    db = db or init_db()
    db.row_factory = sqlite3.Row
    try:
        q = ("SELECT i.* FROM dilutive_instruments i JOIN company c USING (company_id) WHERE c.ticker = ?"
             + ("" if include_retired else " AND i.status = 'outstanding'") + " ORDER BY i.instrument_type, i.name")
        out = []
        for r in db.execute(q, (ticker.upper(),)):
            d = dict(r)
            for k in ("put_dates", "call_terms", "ratio_schedule", "toxic_features", "null_flags"):
                if d.get(k):
                    try:
                        d[k] = json.loads(d[k])
                    except ValueError:
                        pass
            out.append(d)
        return out
    finally:
        db.row_factory = None
