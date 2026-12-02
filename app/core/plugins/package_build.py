"""Validate authored release metadata without loading or rewriting plugin code."""

from pathlib import Path

from app.core.plugins.packages import read_packages


def check_indexes(root: Path, package: str = "app.plugins") -> None:
    read_packages(root, package).validate_registration()
