"""Every place that measures unit-test coverage measures the same code (spec 019 T034).

The source list is written three times: the coverage config, `invoke test-unit`
and the CI unit job. A folder missing from one of them is measured locally and
not in CI, or the other way round.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]


def test_pytest_can_import_the_infrahub_repository() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]

    assert "infrahub" in config["pythonpath"]


def test_the_coverage_config_measures_the_infrahub_repository() -> None:
    sources = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["coverage"]["run"]["source"]

    assert "infrahub" in sources


def test_invoke_test_unit_measures_the_same_sources_as_the_coverage_config() -> None:
    sources = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["coverage"]["run"]["source"]
    tasks = (ROOT / "tasks" / "main.py").read_text()

    for source in sources:
        assert f"--cov={source} " in tasks, source


def test_the_ci_unit_job_measures_the_same_sources_as_the_coverage_config() -> None:
    sources = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["coverage"]["run"]["source"]
    workflow = yaml.safe_load((ROOT / ".github/workflows/quality.yml").read_text())
    runs = " ".join(step.get("run", "") for job in workflow["jobs"].values() for step in job.get("steps", []))

    for source in sources:
        assert f"--cov={source} " in runs, source
