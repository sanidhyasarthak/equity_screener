"""Template: verbose logging for a pytest file in this repo.

How to use
----------
1. Copy this file in tests/ to test_<module>.py (e.g. tests/test_ranker.py).
2. In the copy: delete the `pytestmark = ...skip...` line below, set the logger
   name, and replace the example imports and tests with the real ones.
3. Run with live logs:

       pytest -v --log-cli-level=INFO  tests/test_<module>.py   # one line per check
       pytest -v --log-cli-level=DEBUG tests/test_<module>.py   # plus every input row

   Without --log-cli-level the tests run quietly; pytest still prints the
   captured logs for any test that FAILS, so you see what it was doing.

Conventions (same as tests/test_universe_builder.py)
----------------------------------------------------
- log.info  -> what the test is about, inputs that matter, outputs, each check
- log.debug -> raw rows, full dicts, file paths: noise you only want when digging
- _check()  -> use instead of a bare `assert a == b` so the value is logged
- for floats keep `assert x == pytest.approx(y)` and log the value yourself
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

# from src.quant.ranker import rank_universe   # <- replace with the module under test

log = logging.getLogger("tests.MODULE_NAME")  # <- e.g. "tests.ranker"

# The example tests below are only a template, so pytest skips them.
# DELETE this line in your copy so your real tests run.
pytestmark = pytest.mark.skip(reason="logging template: copy to test_<module>.py and edit")


# ---------------------------------------------------------------------------
# Helpers (copy as-is)
# ---------------------------------------------------------------------------

def _check(label: str, actual: Any, expected: Any) -> None:
    """Log `label -> actual (expected ...)` with OK/FAIL, then assert."""
    status = "OK  " if actual == expected else "FAIL"
    log.info("  [%s] %-55s -> %r (expected %r)", status, label, actual, expected)
    assert actual == expected, f"{label}: got {actual!r}, expected {expected!r}"


def _log_table(title: str, rows: list[dict[str, Any]], columns: list[str]) -> None:
    """Log a list of dicts as an aligned table (useful for ranked outputs)."""
    log.info("  %s (%d rows)", title, len(rows))
    log.info("    " + " | ".join(f"{c:<14}" for c in columns))
    for row in rows:
        log.info("    " + " | ".join(f"{str(row.get(c, '')):<14}" for c in columns))


# ---------------------------------------------------------------------------
# Example tests (delete / replace)
# ---------------------------------------------------------------------------

def test_example_table_driven() -> None:
    log.info("What this test proves, in one sentence")
    cases = [
        # (input, expected)
        ("Stage II", 2),
        ("NA", None),
    ]
    for raw, expected in cases:
        actual = None if raw == "NA" else 2  # <- call the real function here
        _check(f"function({raw!r})", actual, expected)


def test_example_with_table_output() -> None:
    log.info("Ranking example: log the whole result before checking it")
    result = [
        {"ticker": "AAA", "rank": 1, "score": 0.91},
        {"ticker": "BBB", "rank": 2, "score": 0.85},
    ]  # <- replace with the real function's output
    log.debug("  raw result: %s", result)
    _log_table("ranked output", result, ["ticker", "rank", "score"])

    _check("top ticker", result[0]["ticker"], "AAA")
    log.info("  top score = %.2f", result[0]["score"])
    assert result[0]["score"] == pytest.approx(0.91)
