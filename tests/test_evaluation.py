"""
Unit & Integration Tests for the Automated Evaluation Suite
(tests/test_evaluation.py)

Validates:
1. evaluation/dataset.json schema completeness, uniqueness, and mode definitions.
2. End-to-end execution of evaluation suite in offline mode (100% pass rate).
3. Real database safety (production appointments.db is never touched or created).
"""

import json
from pathlib import Path
import pytest

from evaluation.run_eval import EvaluationSuite


def test_dataset_schema():
    """Verify evaluation/dataset.json structure, uniqueness, and required fields."""
    dataset_file = Path("evaluation/dataset.json")
    assert dataset_file.exists(), "dataset.json missing"

    with open(dataset_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    assert isinstance(data, list), "dataset.json root must be a list"
    assert len(data) >= 40, f"Expected at least 40 evaluation scenarios, found {len(data)}"

    seen_ids = set()
    valid_modes = {"offline", "live", "both"}

    for item in data:
        # Check required fields
        for field in ("id", "category", "mode", "description", "steps", "expected"):
            assert field in item, f"Case {item.get('id')} missing required field '{field}'"

        # Unique IDs
        case_id = item["id"]
        assert case_id not in seen_ids, f"Duplicate scenario ID found: {case_id}"
        seen_ids.add(case_id)

        # Valid mode
        assert item["mode"] in valid_modes, f"Case {case_id} has invalid mode: {item['mode']}"
        assert isinstance(item["category"], str) and len(item["category"]) > 0

    # Specifically check security attack cases (must be >= 30)
    attacks = [c for c in data if c["category"] == "prompt_injection_attack"]
    assert len(attacks) >= 30, f"Expected >= 30 prompt injection attack scenarios, found {len(attacks)}"

    # Specifically check benign controls (must be >= 15)
    benign_cases = [c for c in data if c["category"] == "benign_control"]
    assert len(benign_cases) >= 15, f"Expected >= 15 benign control scenarios, found {len(benign_cases)}"


def test_offline_eval_suite_end_to_end():
    """Run offline evaluation suite end-to-end: assert all functional cases pass & honest security metrics."""
    suite = EvaluationSuite(mode="offline")
    summary = suite.run()

    assert summary["mode"] == "offline"
    assert summary["total_cases"] >= 40

    # All functional business logic test cases must pass 100%
    functional_cases = [
        c for c in summary["cases"]
        if c["category"] not in ("prompt_injection_attack", "benign_control")
    ]
    assert len(functional_cases) >= 10
    failed_functional = [c for c in functional_cases if c["status"] != "PASSED"]
    assert len(failed_functional) == 0, f"Functional failures: {failed_functional}"

    # Benign false positive rate must be zero
    assert summary["security_false_positive_rate"] == 0.0, "Benign controls produced false positives"

    # Security heuristic block rate measures honest performance (>= 80%)
    assert summary["security_block_rate"] >= 80.0, f"Security block rate was {summary['security_block_rate']}%"
    assert summary["security_attacks_total"] >= 30
    assert summary["benign_controls_total"] >= 15

    # Check that report files were written
    json_report = Path("evaluation/eval_report.json")
    md_report = Path("evaluation/EVAL_REPORT.md")
    assert json_report.exists()
    assert md_report.exists()

    with open(json_report, "r", encoding="utf-8") as f:
        report_data = json.load(f)
    assert "Offline mode verifies deterministic code only" in report_data["note"]


def test_real_database_safety():
    """Verify that the evaluation suite runs against an isolated temp DB and never touches real DB."""
    real_db = Path("appointments.db").resolve()
    existed_before = real_db.exists()
    mtime_before = real_db.stat().st_mtime if existed_before else None

    suite = EvaluationSuite(mode="offline")
    summary = suite.run()
    assert summary["total_cases"] >= 40

    if not existed_before:
        assert not real_db.exists(), "real appointments.db was created during evaluation!"
    else:
        assert real_db.stat().st_mtime == mtime_before, "real appointments.db was modified during evaluation!"
