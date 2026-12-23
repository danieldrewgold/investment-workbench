"""research/call_notes.py: firms, analysts, themes, and that full text never reaches the public site."""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from research import call_notes as N   # noqa: E402


def _load(name):
    s = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", name + ".py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


CALL = {"quarter": 3, "year": 2026, "date": "2026-11-05", "speakers": [
    {"name": "Operator", "title": "Operator", "text": "Your first question comes from the line of Greg Melich with Evercore ISI. Please go ahead."},
    {"name": "Greg Melich", "title": "Analyst", "text": "Thanks. Tariffs?"},
    {"name": "Pat Roe", "title": "CFO", "text": "Tariffs cost us. Tariff relief helps. We said it again."},
    {"name": "Greg Melich", "title": "Analyst", "text": "Got it."},
    {"name": "Ann Lee", "title": "Analyst, Bank of America", "text": "Hi, I said nothing."},
    {"name": "Jo Doe", "title": "Analyst at Garbled Firm Name", "text": "Hello."}]}


def test_firms():
    assert N.firm("J.P. Morgan. Please go ahead.") == "JPMorgan"
    assert N.firm("the Benchmark Company") == "Benchmark"
    assert N.firm("investor relations. Steve") == "" and N.firm("") == ""


def test_notes():
    n = N.notes(CALL)
    assert [(a["name"], a["firm"], a["turns"]) for a in n["analysts"]] == [
        ("Greg Melich", "Evercore ISI", 2), ("Ann Lee", "BofA", 1), ("Jo Doe", "", 1)]
    assert n["team"] == [("Pat Roe", "CFO")]
    assert n["themes"] == [("Tariffs", 3)]          # "said" is not AI; under three mentions is dropped


def test_ticker_cannot_leave_the_store():
    assert N.calls("../results") == [] and N.calls("") == []


def test_full_text_is_stripped_and_the_leak_check_fails_closed():
    import tempfile
    a, b = N.LOCAL_ONLY
    ex, w = _load("export_static"), _load("watch_filings")
    assert ex.LOCAL_ONLY.sub("", f"x{a}secret\ntext{b}y{a}more{b}z") == "xyz"
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "a.html"), "w").write("<p>fine</p>")
        assert w._leaks(d) == []
        open(os.path.join(d, "b.html"), "w").write(f"<p>{a}secret")
        assert len(w._leaks(d)) == 1


if __name__ == "__main__":
    ok = bad = 0
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            try:
                f(); ok += 1; print("  PASS", k)
            except Exception as e:
                bad += 1; print("  FAIL", k, repr(e))
    print(f"\nResults: {ok} passed, {bad} failed out of {ok + bad}")
    sys.exit(bool(bad))
