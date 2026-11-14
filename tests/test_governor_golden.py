import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.golden_set import _metrics, build_report


def test_governor_golden_set() -> None:
    report = build_report()

    assert report["config"]["baseline_cases"] == 27
    assert report["config"]["adversarial_scenarios"] == 41
    assert report["config"]["adversarial_checks"] == 67
    assert report["config"]["total_cases"] == 94
    assert len(report["config"]["adversarial_author_perspectives"]) >= 10
    assert report["combined"]["n"] == 94
    assert report["combined"]["tp"] == 58
    assert report["combined"]["tn"] == 36
    assert report["combined"]["fp"] == 0
    assert report["combined"]["fn"] == 0
    assert report["combined"]["precision"] == 1.0
    assert report["combined"]["recall"] == 1.0
    assert report["combined"]["f1"] == 1.0
    assert report["combined"]["fails"] == []
    assert {case["block"] for case in report["noise"]["cases"]} == {"noise"}
    assert {case["block"] for case in report["loop"]["cases"]} == {"loop"}
    assert {case["block"] for case in report["citation"]["cases"]} == {"citation"}
    assert {case["block"] for case in report["adversarial"]["cases"]} == {"adversarial"}
    assert {case["block"] for case in report["combined"]["cases"]} == {"combined"}
    assert all(
        case["criterion"] and case["author"]
        for case in report["adversarial"]["cases"]
    )
    assert report["adversarial"]["fails"] == []
    assert report["citation"]["false_positive_rate"] == 0
    assert report["citation"]["false_negative_rate"] == 0

    report_path = Path(__file__).resolve().parents[1] / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    assert report_path.exists()


def test_error_rates_use_class_totals() -> None:
    result = _metrics(
        [
            {"name": "fp", "expected": False, "actual": True},
            {"name": "tn", "expected": False, "actual": False},
            {"name": "tn-2", "expected": False, "actual": False},
            {"name": "tn-3", "expected": False, "actual": False},
            {"name": "fn", "expected": True, "actual": False},
            {"name": "tp", "expected": True, "actual": True},
        ]
    )

    assert result["false_positive_rate"] == 0.25
    assert result["false_negative_rate"] == 0.5


def test_evaluation_report_is_repeatable() -> None:
    assert build_report() == build_report()
