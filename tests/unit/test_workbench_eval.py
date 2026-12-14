"""Keep the public workbench corpus self-contained and reproducible."""

from evals.workbench import load_cases, validation


def test_frozen_workbench_corpus_has_separate_families_and_locatable_gold():
    summary = validation(load_cases())
    assert summary["cases"] == {"development": 18, "blind": 12}
    assert summary["assertions"]["blind"] >= 60
    assert summary["checked_snapshots"] == 21
    assert summary["statuses"]["conflict"] > 0
    assert summary["statuses"]["unverified"] > 0
    assert summary["human_scored"] is False
