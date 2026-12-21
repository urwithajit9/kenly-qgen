from pathlib import Path

from kenly_qgen.evaluate import run_eval

LABELS = Path(__file__).parent.parent / "evals" / "evnx-docs-2026-12-20.jsonl"


def test_cheap_checks_on_the_first_real_run():
    """Baseline for the 23 drafts reviewed by hand (13 good, 5 fix, 5 wrong). The cheap checks alone
    catch 2 wrong and 2 fix without the model, and keep 12 of 13 good ones. Raise these, never lower them."""
    r = run_eval(LABELS)
    assert r["mode"] == "cheap"
    assert r["counts"]["wrong"] == {"passed": 3, "total": 5}
    assert r["counts"]["fix"] == {"passed": 3, "total": 5}
    assert r["counts"]["good"]["passed"] >= 12
