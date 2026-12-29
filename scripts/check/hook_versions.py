"""Check that hook revs match the tool versions pinned in requirements_dev.txt."""

from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
HOOK_REPOS = {
    "ruff": "https://github.com/astral-sh/ruff-pre-commit",
    "yamllint": "https://github.com/adrienverge/yamllint.git",
}


def version_problems(config: str, requirements: str) -> list[str]:
    """Return one message per tool whose hook rev and pin differ or are missing."""
    problems = []
    for tool, repo in HOOK_REPOS.items():
        rev = re.search(rf"repo: {re.escape(repo)}\s+rev: v?(\S+)", config)
        pin = re.search(rf"^{tool}==([^\s;#]+)", requirements, re.MULTILINE)
        if rev is None:
            problems.append(f"{tool}: no rev for {repo} in .pre-commit-config.yaml")
        elif pin is None:
            problems.append(f"{tool}: no `{tool}==` pin in requirements_dev.txt")
        elif rev[1] != pin[1]:
            problems.append(
                f"{tool}: .pre-commit-config.yaml uses {rev[1]}, but "
                f"requirements_dev.txt pins {pin[1]}; update them together"
            )
    return problems


def main() -> None:
    """Compare the two files and fail with one line per problem."""
    problems = version_problems(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
        (ROOT / "requirements_dev.txt").read_text(encoding="utf-8"),
    )
    if problems:
        raise SystemExit("\n".join(problems))


if __name__ == "__main__":
    main()
