"""Template for a test file with verbose logs.

How to use:
1. Copy this file in tests/ to test_<module>.py (e.g. tests/test_ranker.py).
2. In the copy, delete the `pytestmark` skip line, set the logger name, and
   replace the example tests with real ones.
3. Run with live logs:

       uv run pytest -v --log-cli-level=INFO  tests/test_<module>.py
       uv run pytest -v --log-cli-level=DEBUG tests/test_<module>.py

   Without --log-cli-level the tests run quietly, and pytest prints the
   captured logs only for tests that fail.

Conventions, shared with test_universe_builder.py and test_tapetide_client.py:
- log.info for what the test checks, the inputs that matter, and the outputs.
- log.debug for raw rows, full dicts and file paths.
- check(label, actual, expected) from tests/log_helpers.py instead of a bare
  `assert a == b`, so the value is logged.
- For floats keep `assert x == pytest.approx(y)` and log the value yourself.
"""

from __future__ import annotations

import logging

import pytest

from tests.log_helpers import check, log_table

log = logging.getLogger("tests.MODULE_NAME")

pytestmark = pytest.mark.skip(reason="logging template: copy to test_<module>.py and edit")


def test_example_table_driven() -> None:
    log.info("What this test proves, in one sentence")
    cases = [
        ("Stage II", 2),
        ("NA", None),
    ]
    for raw, expected in cases:
        actual = None if raw == "NA" else 2
        check(f"function({raw!r})", actual, expected)


def test_example_with_table_output() -> None:
    log.info("Ranking example: log the whole result before checking it")
    result = [
        {"ticker": "AAA", "rank": 1, "score": 0.91},
        {"ticker": "BBB", "rank": 2, "score": 0.85},
    ]
    log.debug("  raw result: %s", result)
    log_table("ranked output", result, ["ticker", "rank", "score"])

    check("top ticker", result[0]["ticker"], "AAA")
    log.info("  top score = %.2f", result[0]["score"])
    assert result[0]["score"] == pytest.approx(0.91)
