"""Validate authored plugin-index.json files without importing plugin packages."""

import argparse
from pathlib import Path

from app.core.plugins.package_build import check_indexes

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.parse_args()
    try:
        check_indexes(Path(__file__).resolve().parents[1] / "app/plugins")
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
