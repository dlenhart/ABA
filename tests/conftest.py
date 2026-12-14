import os

import pytest

GUARDRAIL_OPT_IN_VARIABLE = "ABA_RUN_GUARDRAIL_TESTS"


def pytest_collection_modifyitems(config, items):
    """Guardrail tests spend real Claude usage, so they run only when explicitly requested."""
    if os.environ.get(GUARDRAIL_OPT_IN_VARIABLE) == "1":
        return
    skip_guardrail = pytest.mark.skip(reason=f"set {GUARDRAIL_OPT_IN_VARIABLE}=1 to run")
    for item in items:
        if "guardrail" in item.keywords:
            item.add_marker(skip_guardrail)
