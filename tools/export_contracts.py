"""Export public business OpenAPI without connecting to runtime dependencies."""

import argparse
import json
from pathlib import Path

from fastapi import FastAPI

from app.core.plugins.loader import PluginCatalog
from app.core.plugins.packages import read_package
from app.core.plugins.route_runtime import managed_router
from app.entrypoints.api import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_VERSION = "0.1.22"
# Only these bundled plugins are part of the public contract. Never import local extensions.
PUBLIC_PLUGIN_FOLDERS = (
    "ai_writing",
    "media_mirror_sender",
    "glossary",
    "route_example",
    "cloudflare_cache",
)


def export_openapi(output: Path) -> None:
    root = PROJECT_ROOT / "app" / "plugins"
    catalog = PluginCatalog(
        tuple(read_package(root / name, "app.plugins").resolve() for name in PUBLIC_PLUGIN_FOLDERS)
    )
    application = create_app(plugins=catalog)
    # Runtime activation requires a database. Mount the public routes statically for this
    # offline export, retaining the host's shared error responses and route order.
    for plugin in catalog.plugins:
        if not plugin.routes:
            raise ValueError(f"Missing public routes for {plugin.info.id}")
        application.include_router(managed_router(plugin, catalog))
    schema = FastAPI.openapi(application)
    schema["paths"] = {
        path: operations for path, operations in schema["paths"].items() if path.startswith("/v1/")
    }
    schema["x-everunfold-contract-version"] = CONTRACT_VERSION
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = output.with_suffix(output.suffix + ".tmp")
    staging.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    staging.replace(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=PROJECT_ROOT / "contracts" / "public-openapi-v0.1.json"
    )
    args = parser.parse_args()
    export_openapi(args.output)
    print(f"Exported public business OpenAPI (contract {CONTRACT_VERSION})")


if __name__ == "__main__":
    main()
