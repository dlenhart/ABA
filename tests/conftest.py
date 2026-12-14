import os

import pytest

# Marker → the environment variable that opts in. These suites spend real Claude usage or are slow.
OPT_IN_MARKERS = {
    "guardrail": "ABA_RUN_GUARDRAIL_TESTS",
    "docker": "ABA_RUN_DOCKER_TESTS",
    "end_to_end": "ABA_RUN_END_TO_END",
}


def pytest_collection_modifyitems(config, items):
    for marker, variable in OPT_IN_MARKERS.items():
        if os.environ.get(variable) == "1":
            continue
        skip = pytest.mark.skip(reason=f"set {variable}=1 to run")
        for item in items:
            if marker in item.keywords:
                item.add_marker(skip)
