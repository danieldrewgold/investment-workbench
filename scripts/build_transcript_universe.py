"""
Build data/transcript_universe.txt: the extra names the nightly transcript job pulls
(beyond researched names), so the analyst map covers who asks on a sector's calls,
not only the stocks we've run.

Sources: the workbench's peer groups (research/peer_registry.PEER_GROUPS) and, if
present, jobdash's sectors.yaml (read only). Names under a market-cap floor are
dropped (yfinance, free): sub-$2B names mostly have no sell-side questioners.
Lines under "# --- manual ---" survive rebuilds; add tickers there by hand.

    python scripts/build_transcript_universe.py                    # $2B floor
    python scripts/build_transcript_universe.py --min-cap 5e9
"""

from __future__ import annotations

import glob
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

OUT = os.path.join("data", "transcript_universe.txt")
JOBDASH_SECTORS = r"C:\Users\Daniel\jobdash\sectors.yaml"
MANUAL = "# --- manual ---"


def jobdash_sectors(path: str) -> dict[str, str]:
    """ticker -> sector from jobdash's sectors.yaml (flow-style entries, some wrapped)."""
    if not os.path.exists(path):
        return {}
    lines, joined = open(path, encoding="utf-8").read().splitlines(), []
    for ln in lines:
        if ln.startswith("    ") and joined:
            joined[-1] += " " + ln.strip()
        else:
            joined.append(ln)
    out = {}
    for ln in joined:
        m = re.match(r"^  ([A-Z0-9][A-Z0-9.\-]*):\s*\{.*?\bsector:\s*([^,}]+)", ln)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def peer_tickers() -> dict[str, str]:
    from research.peer_registry import PEER_GROUPS
    out = {}
    for group, v in PEER_GROUPS.items():
        items = v if isinstance(v, (list, tuple)) else [x for y in (v or {}).values()
                                                      if isinstance(y, (list, tuple)) for x in y]
        for t in items:
            out.setdefault(str(t).upper(), str(group))
    return out


def market_caps(tickers: list[str]) -> dict[str, float]:
    import yfinance as yf

    def one(t):
        try:
            return t, float(yf.Ticker(t.replace(".", "-")).fast_info.get("marketCap") or 0)
        except Exception:
            return t, 0.0
    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one, tickers))


def main() -> None:
    args = sys.argv[1:]
    min_cap = float(args[args.index("--min-cap") + 1]) if "--min-cap" in args else 2e9
    researched = {os.path.basename(f).split("_")[0] for f in glob.glob("data/results/*.json")}
    manual = []
    if os.path.exists(OUT):
        txt = open(OUT, encoding="utf-8").read()
        if MANUAL in txt:
            manual = [ln for ln in txt.split(MANUAL, 1)[1].splitlines() if ln.strip()]
    sector = {**{t: f"peers: {g}" for t, g in peer_tickers().items()}, **jobdash_sectors(JOBDASH_SECTORS)}
    cands = sorted(t for t in sector if t not in researched)
    print(f"{len(cands)} candidates; checking market caps (yfinance)...", flush=True)
    caps = market_caps(cands)
    keep = [t for t in cands if caps.get(t, 0) >= min_cap]
    by_sector: dict[str, list[str]] = {}
    for t in keep:
        by_sector.setdefault(sector[t], []).append(t)
    lines = [f"# Extra tickers for the nightly transcript job (research/av_transcripts.py): latest calls only,",
             f"# for the analyst coverage map. Built by scripts/build_transcript_universe.py from peer groups",
             f"# + jobdash sectors.yaml, market cap >= ${min_cap / 1e9:g}B ({len(keep)} of {len(cands)}).",
             f"# Edit freely below the manual marker; everything above it is rebuilt.", ""]
    for sec in sorted(by_sector):
        names = sorted(by_sector[sec], key=lambda t: -caps.get(t, 0))
        lines.append(f"# {sec}")
        lines += [f"{t:8s} # ${caps[t] / 1e9:,.0f}B" for t in names]
        lines.append("")
    lines += [MANUAL] + manual
    os.makedirs("data", exist_ok=True)
    open(OUT, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"wrote {OUT}: {len(keep)} names across {len(by_sector)} sectors "
          f"(dropped {len(cands) - len(keep)} under the floor or without a quote)")
    for sec in sorted(by_sector, key=lambda s: -len(by_sector[s]))[:20]:
        print(f"  {len(by_sector[sec]):3d}  {sec}")


if __name__ == "__main__":
    main()
