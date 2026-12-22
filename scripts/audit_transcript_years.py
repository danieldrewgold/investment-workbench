"""
Check that every stored Alpha Vantage transcript sits under the right quarter, using the
fiscal year the call itself states (av_transcripts.check_year). Last year's calls filed as
this year's are moved to the quarter and date they belong to. No Alpha Vantage requests.

    python scripts/audit_transcript_years.py           # report only
    python scripts/audit_transcript_years.py --apply   # move files, then republish those tickers
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from research import av_transcripts as A  # noqa: E402


def main() -> None:
    apply = "--apply" in sys.argv
    tickers = sorted(p.name for p in A.STORE.iterdir() if p.is_dir())
    expected = A.all_expected(tickers)
    n = {"ok": 0, "relabel": 0, "stale": 0, "unknown": 0, "no_call": 0}
    touched, form = set(), {}
    for t in tickers:
        moves = []
        for label, q in A.stored(t).items():
            call = next((c for c in expected[t] if c["date"] == q["date"]), None)
            if not call:
                n["no_call"] += 1
                print(f"  no matching earnings 8-K: {t} {label} {q['date']}")
                continue
            v = A.check_year(q["text"], call["label"], call["date"]) if A._ambiguous(call["fye"]) else "ok"
            target = call
            if v == "stale":
                target = next((c for c in expected[t] if c["label"] == A.shift(call["label"], -1)), None)
                form[t] = 0
            n[v] += 1
            if v == "unknown":
                print(f"  unknown: {t} {label} {q['date']}")
            if v == "stale" and target is None:
                print(f"  stale, no earlier 8-K to file it under: {t} {label}")
                continue
            if v == "ok" and call["av_label"] != call["label"]:
                form[t] = 1 if f"quarter={call['label']}" in q["source_url"] else 0
            if target["label"] != label or target["date"] != q["date"]:
                n["relabel"] += v != "stale"
                print(f"  {v}: {t} {label} ({q['date']}) -> {target['label']} ({target['date']})")
                moves.append((label, target, q))
        if apply and moves:
            for label, _, _ in moves:
                A._path(t, label).unlink()
            for _, target, q in moves:
                q.update(year=int(target["label"][:4]), quarter=int(target["label"][-1]), date=target["date"])
                A._path(t, target["label"]).write_text(json.dumps(q), encoding="utf-8")
            touched.add(t)
    print(n, f"| {len(touched)} tickers changed" if apply else "| dry run")
    if apply:
        st = A._state()
        st.pop("year_offset", None)
        st["av_form"] = form
        A._save_state(st)
        for t in sorted(touched):
            A.publish(t)


if __name__ == "__main__":
    main()
