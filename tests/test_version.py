"""The version is written twice (uv reads pyproject.toml, the app reads
dandelion.__version__); `just bump` sets both, and a release needs them equal."""
import re
from pathlib import Path

import dandelion


def test_pyproject_and_package_versions_match():
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    assert re.search(r'^version = "(.+)"$', text, re.M).group(1) == dandelion.__version__
