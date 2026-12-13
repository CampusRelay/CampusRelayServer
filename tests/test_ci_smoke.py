"""Pipeline smoke test.

This test exists only to prove that the CI job actually reaches pytest and
reports a passing suite; it has no application behaviour attached.
"""


def test_ci_pipeline_reaches_pytest():
    assert True
