"""Tests for agentkit.gate pure helpers."""

from __future__ import annotations

from agentkit.gate import StepResult, failed_test_names, summarize


def test_failed_test_names_from_pytest_output() -> None:
    output = "tests/a.py::test_x PASSED\nFAILED tests/a.py::test_y - assert 1 == 2\nFAILED tests/b.py::test_z\n"

    assert failed_test_names(output) == ("tests/a.py::test_y", "tests/b.py::test_z")


def test_failed_test_names_from_gradle_and_jest_output() -> None:
    output = "OrderTest > createsOrder() FAILED\n  ✗ renders the cart\n"

    names = failed_test_names(output)

    assert "OrderTest > createsOrder()" in names
    assert "renders the cart" in names


def test_failed_test_names_deduplicates_and_caps() -> None:
    output = "\n".join([f"FAILED t.py::test_{i}" for i in range(30)] + ["FAILED t.py::test_0"])

    names = failed_test_names(output)

    assert len(names) == 20
    assert len(set(names)) == 20


def test_failed_test_names_empty_for_clean_output() -> None:
    assert failed_test_names("all good\n") == ()


def test_summarize_marks_steps() -> None:
    steps = (
        StepResult("lint", True, 1.0),
        StepResult("test_unit", False, 2.0, failed_tests=("a", "b")),
        StepResult("e2e", False, 3.0, timed_out=True),
    )

    assert summarize(steps) == "lint ✓ test_unit ✗ (2 failed) e2e ✗ (timeout)"


def test_summarize_with_no_steps() -> None:
    assert summarize(()) == "no steps"
