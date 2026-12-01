"""Build release metadata from trusted SDK entry points, outside application processes."""

import argparse
from pathlib import Path

from app.core.plugins.package_build import build_indexes

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        build_indexes(Path(__file__).resolve().parents[1] / "app/plugins", check=args.check)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
