"""Authored plugin metadata is validated independently of runtime registration."""

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import Settings, load_settings
from app.core.database import Database
from app.core.plugins.loader import PluginCatalog
from app.core.plugins.package_build import check_indexes
from app.core.plugins.packages import read_package, read_packages
from app.core.plugins.state import CATALOG_KEY, enabled_ids, plugin_availability
from app.modules.content.models import SiteSettings
from app.modules.settings.backend_plugins import install_backend_plugins

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/development/backend-plugins.md"


def example(language: str) -> str:
    guide = GUIDE.read_text(encoding="utf-8")
    return guide.split(f"```{language}\n", 1)[1].split("\n```", 1)[0] + "\n"


def write_plugin(
    root: Path,
    folder: str,
    identity: str = "example.note",
    **fields: Any,
) -> Path:
    location = root / folder
    location.mkdir(parents=True)
    metadata = {"id": identity, "title": "Note", "version": "1.0.0", **fields}
    (location / "plugin-index.json").write_text(
        json.dumps({"format": 3, "info": metadata}), encoding="utf-8"
    )
    (location / "plugin.py").write_text(
        "raise RuntimeError('unrequested import')", encoding="utf-8"
    )
    return location


def test_metadata_validation_orders_dependencies_without_imports_or_writes(tmp_path: Path) -> None:
    root = tmp_path / "fixture_release"
    child = write_plugin(root, "first", "example.child", requires=["example.note"])
    base = write_plugin(root, "last")
    before = {file: file.read_bytes() for file in root.rglob("*") if file.is_file()}
    with patch.object(importlib, "import_module", side_effect=AssertionError("unexpected import")):
        check_indexes(root, root.name)
        catalog = read_packages(root, root.name)
        assert [p.info.id for p in catalog.plugins] == ["example.note", "example.child"]
        assert not any(row["shortcodes"] for row in catalog.snapshot())
    assert before == {file: file.read_bytes() for file in root.rglob("*") if file.is_file()}
    (base / "plugin-index.json").unlink()
    invalid = read_packages(root, root.name)
    assert not invalid.plugins
    assert set(invalid.invalid_packages) == {base.name, "example.child"}
    assert child.is_dir()


@pytest.mark.parametrize(
    ("reference", "runtime"),
    [
        ("@assets/preview.png", "/plugin-assets/example.note/preview.png"),
        ("@plugin-assets/example.other/preview.png", "/plugin-assets/example.other/preview.png"),
        (
            "@plugin-assets/frontend/example.other/preview.png",
            "@plugin-assets/frontend/example.other/preview.png",
        ),
    ],
)
def test_index_preserves_preview_and_resolves_without_import(
    tmp_path: Path, reference: str, runtime: str
) -> None:
    folder = write_plugin(tmp_path, "notes", preview=reference)
    (folder / "assets").mkdir()
    (folder / "assets/preview.png").touch()
    installed = read_package(folder, tmp_path.name)
    assert installed.info.preview == runtime
    assert json.loads((folder / "plugin-index.json").read_bytes())["info"]["preview"] == reference


def test_build_identity_tracks_metadata_and_code_but_ignores_json_layout(tmp_path: Path) -> None:
    folder = write_plugin(tmp_path, "notes")
    index = folder / "plugin-index.json"
    original = read_package(folder, tmp_path.name).info.build
    data = json.loads(index.read_bytes())
    index.write_text(json.dumps(data, sort_keys=True, indent=4))
    assert read_package(folder, tmp_path.name).info.build == original
    data["info"]["version"] = "2.0.0"
    index.write_text(json.dumps(data))
    updated = read_package(folder, tmp_path.name).info.build
    assert updated != original
    (folder / "plugin.py").write_text("# new release")
    assert read_package(folder, tmp_path.name).info.build not in {original, updated}


@pytest.mark.parametrize("key", ["routes", "shortcodes", "tasks", "workspace", "cache_events"])
def test_operational_fields_are_rejected(tmp_path: Path, key: str) -> None:
    fields: dict[str, Any] = {key: []}
    folder = write_plugin(tmp_path, "notes", **fields)
    with pytest.raises(ValueError, match="Unexpected plugin metadata fields"):
        read_package(folder, tmp_path.name)
    data = json.loads((folder / "plugin-index.json").read_bytes())
    data["info"].pop(key)
    data[key] = []
    (folder / "plugin-index.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="format 3"):
        read_package(folder, tmp_path.name)


def test_conflicting_contributions_only_claimed_by_active_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "conflicting_plugins"
    for name in ("one", "two"):
        folder = write_plugin(root, name, "example." + name)
        (folder / "plugin.py").write_text(example("python"))
    monkeypatch.syspath_prepend(str(tmp_path))
    catalog = read_packages(root, root.name)
    catalog.validate_registration()
    data = {CATALOG_KEY: catalog.snapshot(), "extensions": {"enabled_plugins": ["example.two"]}}
    assert list(plugin_availability(data, catalog).ready) == ["example.two"]
    data["extensions"] = {"enabled_plugins": ["example.one", "example.two"]}
    assert list(plugin_availability(data, catalog).ready) == ["example.one"]


def test_duplicate_plugin_id_reports_both_sources(tmp_path: Path) -> None:
    left = write_plugin(tmp_path, "left")
    right = write_plugin(tmp_path, "right")
    write_plugin(tmp_path, "third")
    write_plugin(tmp_path, "child", "example.child", requires=["example.note"])
    write_plugin(tmp_path, "valid", "example.valid")
    (tmp_path / "link").symlink_to(tmp_path / "valid", target_is_directory=True)
    write_plugin(tmp_path, "bad-name", "example.invalid")
    catalog = read_packages(tmp_path, tmp_path.name)
    assert [p.info.id for p in catalog.plugins] == ["example.valid"]
    assert catalog.directory("example.note") is None
    assert catalog.directory("example.child") is None
    assert "bad-name" in catalog.invalid_packages
    assert "link" in catalog.invalid_packages
    with pytest.raises(ValueError, match="Duplicate backend plugin") as error:
        check_indexes(tmp_path, tmp_path.name)
    assert all(text in str(error.value) for text in (str(left), str(right), "example.note"))


@pytest.fixture
def guide_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    shutil.copytree(
        ROOT / "app",
        checkout / "app",
        ignore=lambda directory, names: {
            name
            for name in names
            if name == "__pycache__" or (name == "plugins" and Path(directory) == ROOT / "app")
        },
    )
    extensions = checkout / "app/plugins"
    folder = write_plugin(extensions, "custom_note")
    (folder / "plugin-index.json").write_text(example("json"), encoding="utf-8")
    (folder / "plugin.py").write_text(example("python"), encoding="utf-8")
    (extensions / "__init__.py").touch()
    tools = checkout / "tools"
    tools.mkdir()
    for file in ("__init__.py", "build_plugin_indexes.py", "register_backend_plugins.py"):
        shutil.copy2(ROOT / "tools" / file, tools / file)
    return checkout


def run_tool(
    checkout: Path, module: str, *args: str, database: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(checkout),
        "CONFIG_FILE": str(ROOT / "config.example.toml"),
    }
    if database:
        env["DATABASE_URL"] = database
    return subprocess.run(
        [sys.executable, "-m", f"tools.{module}", *args],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_guide_checkout_checks_and_registers_without_import(guide_checkout: Path) -> None:
    folder = guide_checkout / "app/plugins/custom_note"
    with (folder / "plugin.py").open("a") as source:
        source.write("\nraise RuntimeError('must not run during registration')\n")
    checked = run_tool(guide_checkout, "build_plugin_indexes", "--check")
    assert checked.returncode == 0, checked.stderr
    preview = run_tool(guide_checkout, "register_backend_plugins")
    assert preview.returncode == 0 and preview.stdout.strip() == "example.note 1.0.0"
    (folder / "plugin-index.json").unlink()
    rejected = run_tool(guide_checkout, "register_backend_plugins")
    assert rejected.returncode == 1 and "custom_note" in rejected.stderr
    assert "must not run" not in rejected.stderr


def test_read_only_deployment_warns_on_invalid_metadata_and_lists_healthy_packages(
    guide_checkout: Path,
) -> None:
    root = guide_checkout / "app/plugins"
    bad = write_plugin(root, "broken", "vendor.broken")
    (bad / "plugin-index.json").write_text("{", encoding="utf-8")
    strict = run_tool(guide_checkout, "register_backend_plugins")
    assert strict.returncode != 0 and "broken" in strict.stderr
    result = run_tool(
        guide_checkout,
        "register_backend_plugins",
        "--deployment",
        "--config",
        str(guide_checkout / "absent-config.toml"),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "example.note 1.0.0"
    assert "Skipping backend plugin broken" in result.stderr
    assert "Keeping existing backend plugin catalog" in result.stderr


def test_read_only_deployment_propagates_discovery_infrastructure_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import register_backend_plugins

    monkeypatch.setattr(sys, "argv", ["register_backend_plugins", "--deployment"])
    with (
        patch.object(register_backend_plugins, "plugin_catalog", side_effect=OSError("disk error")),
        pytest.raises(OSError, match="disk error"),
    ):
        register_backend_plugins.main()


def test_deployment_keeps_catalog_when_release_index_is_missing(test_settings: Settings) -> None:
    session = AsyncMock()
    catalog = PluginCatalog((), ("local_plugin",))
    with patch("app.modules.settings.backend_plugins.plugin_catalog", return_value=catalog):
        with pytest.raises(ValueError, match="local_plugin"):
            asyncio.run(install_backend_plugins(session, test_settings))
        assert not asyncio.run(
            install_backend_plugins(session, test_settings, keep_catalog_on_plugin_error=True)
        )
    assert not session.mock_calls


def test_guide_registers_disabled_and_idempotently(
    guide_checkout: Path, disposable_postgres: str
) -> None:
    settings = load_settings(
        ROOT / "config.example.toml", environ={"DATABASE_URL": disposable_postgres}
    )
    migration = Config(str(ROOT / "migrations/alembic.ini"))
    migration.attributes["settings"] = settings
    command.upgrade(migration, "head")
    built = run_tool(guide_checkout, "build_plugin_indexes")
    assert built.returncode == 0, built.stderr
    for result in ("applied", "unchanged"):
        installed = run_tool(
            guide_checkout, "register_backend_plugins", "--apply", database=disposable_postgres
        )
        assert installed.returncode == 0, installed.stderr
        assert f"catalog {result}" in installed.stdout
    (guide_checkout / "app/plugins/custom_note/plugin-index.json").unlink()
    rejected = run_tool(
        guide_checkout, "register_backend_plugins", "--apply", database=disposable_postgres
    )
    assert rejected.returncode != 0 and "custom_note" in rejected.stderr

    deployment = run_tool(
        guide_checkout,
        "register_backend_plugins",
        "--apply",
        "--deployment",
        database=disposable_postgres,
    )
    assert deployment.returncode == 0, deployment.stderr
    assert "Keeping existing backend plugin catalog" in deployment.stderr

    async def inspect_site() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session_factory() as session:
                site = await session.get(SiteSettings, 1)
                assert site is not None and enabled_ids(site.data) == set()
                (entry,) = site.data[CATALOG_KEY]
                assert entry["info"]["id"] == "example.note"
                assert entry["shortcodes"] == []
        finally:
            await db.close()

    asyncio.run(inspect_site())
