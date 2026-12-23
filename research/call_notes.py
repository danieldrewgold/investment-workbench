"""
Facts from earnings calls for companies with a transcript but no research run: who
spoke, which analysts asked and from which firm, and what came up most. Plain text
matching over data/transcripts_av; no model, no network (except `--names`).

The transcripts themselves are licensed for personal use, so the public site carries
these facts only. The full text shows on the local dashboard, inside LOCAL_ONLY
markers that scripts/export_static.py strips and scripts/watch_filings.py checks for.

    python -m research.call_notes --names    # look up missing company names (yfinance)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "data" / "transcripts_av"
NAMES = ROOT / "data" / "call_names.json"
UNIVERSE = ROOT / "data" / "transcript_universe.txt"
LOCAL_ONLY = ("<!--local-only-->", "<!--/local-only-->")

# Speech-to-text and suffix variants -> one display name. Only firms listed here are shown.
_FIRMS = {
    "Morgan Stanley": "", "JPMorgan": "jp morgan|j p morgan|jpmorgan chase", "Goldman Sachs": "goldman",
    "BofA": "bank of america|bofa securities|bank of america merrill lynch|b of a", "Citi": "citigroup|citibank",
    "Barclays": "", "UBS": "", "Jefferies": "", "Wells Fargo": "", "Deutsche Bank": "", "Evercore ISI": "evercore",
    "Bernstein": "sanford bernstein|alliancebernstein|bernstein societe generale|sg bernstein|ab bernstein",
    "TD Cowen": "cowen|td cown", "Raymond James": "", "Stifel": "stifel nicolaus", "Piper Sandler": "piper",
    "RBC Capital Markets": "rbc|royal bank of canada", "BMO Capital Markets": "bmo|bank of montreal", "StoneX": "stonix", "CBRE": "", "LightShed Partners": "lightshed", "Capital One": "",
    "Barrington Research": "barrington", "Cleveland Research": "", "Longbow Research": "longbow", "R5 Capital": "", "Williams Trading": "", "KeyBanc": "keybanc capital markets|key banc|key bank",
    "Truist": "truist securities", "Mizuho": "mizuho securities", "Oppenheimer": "", "Guggenheim": "guggenheim securities|guggenheim partners",
    "Wolfe Research": "wolfe", "William Blair": "", "Baird": "robert w baird|rw baird|r w baird", "Needham": "needham and company",
    "Cantor Fitzgerald": "cantor", "Citizens": "citizens jmp|jmp securities|citizens capital markets", "BTIG": "",
    "Telsey Advisory Group": "telsey|telsey advisory|tag", "Melius Research": "melius", "Rothschild & Co Redburn": "redburn|rothschild|rothschild and co redburn|redburn atlantic",
    "HSBC": "", "BNP Paribas": "bnp|bnp paribas exane|exane bnp paribas|exane", "Scotiabank": "", "Loop Capital": "loop",
    "Wedbush": "wedbush securities", "Rosenblatt": "rosenblatt securities", "Susquehanna": "", "Benchmark": "the benchmark company|benchmark company",
    "Leerink Partners": "leerink|svb leerink", "Northland": "northland capital markets", "Craig-Hallum": "craig hallum",
    "DA Davidson": "d a davidson|davidson", "MoffettNathanson": "moffett nathanson", "Consumer Edge": "consumer edge research",
    "Seaport Research Partners": "seaport|seaport global", "Gordon Haskett": "", "Roth Capital": "roth|roth mkm|roth capital partners",
    "Macquarie": "", "Stephens": "stephens inc", "CFRA": "", "CJS Securities": "cjs", "Texas Capital": "texas capital bank",
    "TPH": "tudor pickering holt|tudor pickering", "Vertical Research Partners": "vertical research", "Canaccord Genuity": "canaccord",
    "Santander": "", "Argus Research": "argus", "Morningstar": "", "Freedom Capital Markets": "freedom broker", "Nomura": "",
    "Arete Research": "arete", "New Street Research": "new street", "Zelman": "zelman and associates", "Green Street": "",
    "Northcoast Research": "northcoast", "Autonomous Research": "autonomous", "Heartland": "", "Compass Point": "", "KBW": "keefe bruyette and woods|keefe bruyette",
    "Goodbody": "", "Kepler Cheuvreux": "kepler", "Berenberg": "", "Daiwa": "", "Erste Group": "erste", "Hedgeye": "", "Pivotal Research": "pivotal",
    "Monness Crespi Hardt": "monness", "Edgewater Research": "edgewater", "Jones Trading": "jonestrading", "B. Riley": "b riley|b riley securities",
    "Lake Street": "lake street capital markets", "Sidoti": "sidoti and company", "Noble Capital Markets": "", "Ladenburg Thalmann": "ladenburg",
}


def _norm(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower().replace("&", " and ").replace(".", " "))
    return re.sub(r"\s+", " ", re.sub(r"\b(llc|inc|ltd|securities|and co)\b", " ", s)).strip()


_FIRM_IDX = {_norm(a): name for name, al in _FIRMS.items() for a in [name, *filter(None, al.split("|"))]}


def firm(raw: str) -> str:
    """The firm named at the start of `raw`, or ''. Longest match first."""
    w = _norm(raw).split()
    w = w[1:] if w[:1] == ["the"] else w
    for k in range(min(len(w), 6), 0, -1):
        if " ".join(w[:k]) in _FIRM_IDX:
            return _FIRM_IDX[" ".join(w[:k])]
    return ""


THEMES = {
    "Tariffs": r"\btariffs?\b", "AI": r"\bAI\b|\bartificial intelligence\b", "GLP-1": r"\bGLP[- ]?1s?\b",
    "Pricing": r"\bpricing\b|\bprice (?:increase|cut|investment)s?\b", "Promotions": r"\bpromotion(?:s|al)?\b",
    "Consumer": r"\bconsumers?\b", "Traffic": r"\btraffic\b", "Inflation": r"\binflation(?:ary)?\b",
    "Labor": r"\blabor\b|\bwages?\b", "Margins": r"\bmargins?\b", "Buybacks": r"\bbuybacks?\b|\b(?:share|stock) repurchases?\b",
    "Inventory": r"\binventor(?:y|ies)\b", "Capex": r"\bcapex\b|\bcapital expenditures?\b", "China": r"\bChina\b",
    "M&A": r"\bacquisitions?\b|\bM&A\b|\bdivestitures?\b", "Housing": r"\bhousing\b|\bmortgage rates?\b",
    "Interest rates": r"\binterest rates?\b", "FX": r"\bforeign exchange\b|\bcurrency\b|\bFX\b", "Oil prices": r"\boil prices?\b|\bBrent\b|\bWTI\b",
    "Loyalty": r"\bloyalty\b", "E-commerce": r"\be-?commerce\b", "Weather": r"\bweather\b", "Restructuring": r"\brestructuring\b|\blayoffs?\b",
}
_THEMES = {k: re.compile(v, 0 if k in ("AI", "China", "FX") else re.I) for k, v in THEMES.items()}
_NAME = r"[A-Z][\w.'’\-]*(?:\s+(?:(?:de|van|von|di|la)\s+)?[A-Z][\w.'’\-]*){1,3}"
_INTRO = re.compile(rf"(?:from|is|to|hear from)\s+(?:the\s+line\s+of\s+)?(?P<n>{_NAME})\s*,?\s+(?:with|from|of|at)\s+(?P<f>[^\n]{{2,60}})")
_ANALYST = re.compile(r"(?i)\banalyst\b(?:\s*(?:,|\bat\b|\bwith\b|-|–)\s*(?P<f>.+))?$")
_PLACEHOLDER = re.compile(r"(?i)^(?:analyst|speaker|unknown|unidentified|operator|spk)\b|\d")
_NOT_MGMT = re.compile(r"(?i)operator|analyst|^host$|^speaker|^unknown|^$")


def _last(n: str) -> str:
    return n.lower().split()[-1] if n.split() else ""


def notes(call: dict) -> dict:
    """{quarter, year, date, team: [(name, title)], analysts: [{name, firm, turns}], themes: [(label, count)]}"""
    sp = [s for s in call.get("speakers") or [] if (s.get("text") or "").strip()]
    intro = {}
    for s in sp:
        if re.search(r"(?i)operator|investor relations", f"{s.get('name')} {s.get('title')}"):
            for m in _INTRO.finditer(s["text"]):
                f = firm(m["f"])
                if f:
                    intro.setdefault(_last(m["n"]), f)
    team, asked = {}, {}
    for s in sp:
        name, title = (s.get("name") or "").strip(), (s.get("title") or "").strip()
        if not name or _PLACEHOLDER.search(name):
            continue
        m = _ANALYST.search(title)
        if m:
            a = asked.setdefault(_last(name), {"name": name, "firm": "", "turns": 0})
            a["turns"] += 1
            a["firm"] = a["firm"] or firm(m["f"] or "") or intro.get(_last(name), "")
        elif not _NOT_MGMT.search(title):
            team.setdefault(name, title)
    said = " ".join(s["text"] for s in sp) or call.get("text") or ""
    counts = [(k, len(rx.findall(said))) for k, rx in _THEMES.items()]
    return {"quarter": call.get("quarter"), "year": call.get("year"), "date": str(call.get("date") or "")[:10],
            "team": list(team.items()), "analysts": list(asked.values()),
            "themes": sorted([c for c in counts if c[1] >= 3], key=lambda c: -c[1])}


_CACHE: dict[str, tuple[float, dict]] = {}


def calls(ticker: str, *, raw: bool = False) -> list[dict]:
    """Notes (or the stored calls) for one ticker, newest first."""
    out = []
    for f in (STORE / ticker).glob("*.json") if re.fullmatch(r"[A-Z0-9.\-]+", ticker) else []:
        try:
            m = f.stat().st_mtime
            if raw or _CACHE.get(str(f), (None,))[0] != m:
                d = json.loads(f.read_text(encoding="utf-8"))
                if raw:
                    out.append(d)
                    continue
                _CACHE[str(f)] = (m, notes(d))
            out.append(_CACHE[str(f)][1])
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda c: str(c.get("date") or ""), reverse=True)


_HAVE: dict = {}


def library(researched) -> list[str]:
    """Tickers with a call on file and no research run (their call goes on the research page instead)."""
    import time
    if not _HAVE or time.time() - _HAVE["at"] > 60:     # every page asks; the folder changes nightly
        have = {p.parent.name for p in STORE.glob("*/*.json")}
        if "GOOGL" in have:
            have.discard("GOOG")                        # one call, two share classes
        _HAVE.update(at=time.time(), have=have)
    return sorted(_HAVE["have"] - set(researched))


def sectors() -> dict[str, str]:
    out, cur = {}, ""
    for ln in UNIVERSE.read_text(encoding="utf-8").splitlines() if UNIVERSE.exists() else []:
        if ln.startswith("# "):
            cur = ln[2:].strip()
        elif re.match(r"[A-Z]", ln):
            out[ln.split()[0]] = cur.removeprefix("peers: ").replace("_", " ").capitalize() if cur.startswith("peers: ") else cur if len(cur) < 30 else ""
    return out


def names() -> dict[str, str]:
    try:
        return json.loads(NAMES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def refresh_names(tickers) -> int:
    import concurrent.futures as cf
    import yfinance as yf
    known = names()

    def one(t):
        try:
            i = yf.Ticker(t.replace(".", "-")).info or {}
            return t, i.get("shortName") or i.get("longName") or ""
        except Exception:
            return t, ""
    with cf.ThreadPoolExecutor(5) as ex:
        new = {t: n for t, n in ex.map(one, [t for t in tickers if t not in known]) if n}
    if new:
        NAMES.write_text(json.dumps({**known, **new}, indent=1, sort_keys=True), encoding="utf-8")
    return len(new)


if __name__ == "__main__" and "--names" in sys.argv:
    print(f"{refresh_names(library([]))} names added")
