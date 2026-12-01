"""Install the example tasks used by isolated scheduler and worker process tests."""

import asyncio
import subprocess
import sys
from pathlib import Path

from app.core.config import load_settings
from app.core.database import Database
from app.modules.content.models import SiteSettings


def install_runtime_example(config_file: Path, environment: dict[str, str]) -> None:
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.register_backend_plugins",
            "--config",
            str(config_file),
            "--apply",
        ],
        cwd=root,
        env=environment,
        check=True,
        capture_output=True,
    )

    async def enable() -> None:
        settings = load_settings(config_file)
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                site = await session.get(SiteSettings, 1, with_for_update=True)
                assert site is not None
                site.data = {**site.data, "extensions": {"enabled_plugins": ["example.runtime"]}}
                await session.commit()
        finally:
            await database.close()

    asyncio.run(enable())
