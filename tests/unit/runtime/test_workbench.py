from pathlib import Path

import pytest

from aba.runtime.workbench import workbench_name_for


def test_workbench_name_for_path_with_spaces():
    assert workbench_name_for(Path("/x/App Builder (ABA)")) == "aba-app-builder-aba-workbench"


def test_long_names_are_trimmed():
    name = workbench_name_for(Path("/x/" + "very-long-name-" * 10))
    assert len(name) <= len("aba--workbench") + 40
    assert not name.replace("-workbench", "").endswith("-")


def test_unusable_name_raises():
    with pytest.raises(ValueError):
        workbench_name_for(Path("/x/!!!"))
