"""Inspect or explicitly apply locally installed Python plugins; never runs migrations."""

import argparse
import asyncio
import logging

from app.core.config import load_settings
from app.core.database import Database
from app.core.plugins.loader import plugin_catalog
from app.modules.settings.backend_plugins import install_backend_plugins


async def apply(config: str | None, *, deployment: bool = False) -> None:
    settings = load_settings(config)
    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session_factory() as session:
            changed = await install_backend_plugins(
                session, settings, keep_catalog_on_plugin_error=deployment
            )
    finally:
        await database.close()
    print(
        "Backend plugin catalog applied; delivery queued."
        if changed
        else "Backend plugin catalog unchanged."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", default=None, help="默认读取 CONFIG_FILE，未设置时使用项目根目录 config.yaml"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Persist declarations and enqueue public settings"
    )
    parser.add_argument(
        "--deployment",
        action="store_true",
        help="Keep the existing catalog on plugin validation errors",
    )
    args = parser.parse_args()
    if args.deployment and args.apply:
        asyncio.run(apply(args.config, deployment=True))
        return
    catalog = plugin_catalog()
    try:
        catalog.validate_registration()
    except ValueError as error:
        if not args.deployment:
            parser.exit(1, f"{error}\n")
        logging.getLogger(__name__).warning("Keeping existing backend plugin catalog: %s", error)
    for plugin in catalog.plugins:
        print(f"{plugin.info.id} {plugin.info.version}")
    if args.apply:
        asyncio.run(apply(args.config))


if __name__ == "__main__":
    main()
