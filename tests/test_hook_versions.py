"""Tests for the check that hook revs match the development tool pins."""

from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.check.hook_versions import main, version_problems

CONFIG = """\
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.17.8
    hooks:
      - id: ruff-check
  - repo: https://github.com/adrienverge/yamllint.git
    rev: v1.38.0
    hooks:
      - id: yamllint
"""
REQUIREMENTS = "pytest<9.3\nruff==0.17.8\nyamllint==1.38.0\n"


def test_matching_versions_pass() -> None:
    """The ``v`` prefix on a hook rev is not a difference."""
    assert not version_problems(CONFIG, REQUIREMENTS)


@pytest.mark.parametrize(
    ("tool", "old", "new"),
    [("ruff", "0.17.8", "0.17.9"), ("yamllint", "1.38.0", "1.39.0")],
)
def test_requirements_only_bump_is_reported(tool: str, old: str, new: str) -> None:
    """A bump to one file names the tool and both versions."""
    problems = version_problems(CONFIG, REQUIREMENTS.replace(old, new))
    assert len(problems) == 1
    assert problems[0].startswith(f"{tool}:")
    assert old in problems[0]
    assert new in problems[0]


def test_missing_versions_are_reported() -> None:
    """An absent rev or exact pin fails instead of silently skipping the tool."""
    assert len(version_problems("repos: []\n", REQUIREMENTS)) == 2
    loose = REQUIREMENTS.replace("ruff==", "ruff>=")
    assert version_problems(CONFIG, loose) == [
        "ruff: no `ruff==` pin in requirements_dev.txt"
    ]


def test_main_reports_problems() -> None:
    """The command passes on matching files and exits with the problems if not."""
    with patch.object(Path, "read_text", side_effect=[CONFIG, REQUIREMENTS]):
        main()
    outdated = REQUIREMENTS.replace("0.17.8", "0.17.9")
    with (
        patch.object(Path, "read_text", side_effect=[CONFIG, outdated]),
        pytest.raises(SystemExit, match="ruff: .*update them together"),
    ):
        main()
