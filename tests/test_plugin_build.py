"""Offline releases retain their source provenance and publish a validated batch."""

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import Settings, load_settings
from app.core.database import Database
from app.core.plugins import loader
from app.core.plugins.package_build import build_indexes
from app.core.plugins.packages import read_package
from app.core.plugins.state import CATALOG_KEY, enabled_ids
from app.modules.content.models import SiteSettings
from app.modules.settings.backend_plugins import install_backend_plugins

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/development/backend-plugins.md"


def guide_plugin() -> str:
    return GUIDE.read_text(encoding="utf-8").split("```python\n", 1)[1].split("\n```", 1)[0] + "\n"


def shortcode_plugin(
    owner: str = "example.note",
    name: str = "example:note",
    *,
    shortcode_id: str | None = None,
    requires: tuple[str, ...] = (),
) -> str:
    return f"""from app.plugin_sdk import define_plugin, ShortcodeSource
def setup(registry):
    source = ShortcodeSource(name={name!r}, title="Note", html="{{{{content}}}}")
    registry.shortcodes.register(source, identity={shortcode_id!r})
plugin = define_plugin(id={owner!r}, title="Note", setup=setup, requires={requires!r})
"""


def write_plugin(root: Path, folder: str, source: str) -> Path:
    location = root / folder
    location.mkdir(parents=True)
    (location / "plugin.py").write_text(source, encoding="utf-8")
    return location


@pytest.fixture
def custom_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.syspath_prepend(str(tmp_path))
    return tmp_path / f"author_{uuid4().hex}"


def test_trusted_builder_enumerates_imports_and_hashes_each_source_once(
    custom_sources: Path,
) -> None:
    root = custom_sources
    # Folder order is deliberately the opposite of declaration dependency order.
    child = write_plugin(
        root,
        "first",
        shortcode_plugin("example.child", "example:child", requires=("example.note",)),
    )
    base = write_plugin(root, "last", shortcode_plugin())
    with (
        patch.object(loader, "plugin_folders", wraps=loader.plugin_folders) as folders,
        patch.object(loader, "directory_digest", wraps=loader.directory_digest) as digests,
        patch.object(importlib, "import_module", wraps=importlib.import_module) as imports,
        patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as reads,
    ):
        build_indexes(root, root.name)
    folders.assert_called_once_with(root, root.name)
    assert [item.args[0] for item in digests.call_args_list] == [child, base]
    assert [item.args[0] for item in reads.call_args_list] == [
        child / "plugin.py",
        base / "plugin.py",
    ]
    assert [m.args[0] for m in imports.call_args_list if m.args[0].startswith(root.name)] == [
        f"{root.name}.first.plugin",
        f"{root.name}.last.plugin",
    ]
    assert [p.info.id for p in loader.discover_plugins(root, root.name).plugins] == [
        "example.note",
        "example.child",
    ]
    for folder in (child, base):
        index = json.loads((folder / "plugin-index.json").read_bytes())
        assert index["source"] == loader.directory_digest(folder)


SHARED_ID = "adb9f21f-71b1-4cad-9f4a-a781a474e3c9"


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
    custom_sources: Path, reference: str, runtime: str
) -> None:
    root = custom_sources
    entry = f"""from app.plugin_sdk import define_plugin
plugin = define_plugin(id="example.note", title="Note", preview={reference!r}, setup=lambda r: None)
"""
    folder = write_plugin(root, "notes", entry)
    (folder / "assets").mkdir()
    (folder / "assets/preview.png").touch()
    build_indexes(root, root.name)
    info = json.loads((folder / "plugin-index.json").read_bytes())["info"]
    assert info["preview"] == reference
    with patch.object(importlib, "import_module", side_effect=AssertionError("unexpected import")):
        installed = read_package(folder, root.name)
        assert installed.info.preview == runtime
    assert installed.resolve().info == installed.info


@pytest.mark.parametrize(
    ("owner", "name", "uuid", "key"),
    [
        ("example.note", "other", None, "Duplicate backend plugin: example.note"),
        ("example.second", "example:note", None, "Duplicate backend shortcode name: example:note"),
        ("example.second", "other", SHARED_ID, f"Duplicate backend shortcode ID: {SHARED_ID}"),
    ],
)
def test_conflicts_identify_both_origins_and_the_actual_key(
    custom_sources: Path, owner: str, name: str, uuid: str | None, key: str
) -> None:
    root = custom_sources
    left = write_plugin(root, "alpha_folder", shortcode_plugin(shortcode_id=uuid))
    right = write_plugin(root, "beta_folder", shortcode_plugin(owner, name, shortcode_id=uuid))
    with pytest.raises(ValueError) as failure:
        build_indexes(root, root.name)
    assert all(
        text in str(failure.value) for text in [key, "example.note", owner, str(left), str(right)]
    )
    assert not list(root.rglob("plugin-index.json"))


def test_missing_dependency_identifies_owner_and_required_plugin(custom_sources: Path) -> None:
    root = custom_sources
    folder = write_plugin(root, "child", shortcode_plugin(requires=("missing.base",)))
    with pytest.raises(ValueError, match="Missing") as failure:
        build_indexes(root, root.name)
    assert all(text in str(failure.value) for text in [str(folder), "example.note", "missing.base"])


@pytest.mark.parametrize("kill_owner", [False, True], ids=["finish", "kill"])
def test_concurrent_check_waits_for_publication_and_recovers_after_process_exit(
    custom_sources: Path, tmp_path: Path, kill_owner: bool
) -> None:
    root = custom_sources
    folder = write_plugin(root, "notes", shortcode_plugin())
    index = folder / "plugin-index.json"
    index.write_bytes(b"old")
    first = (
        write_plugin(root, "first", shortcode_plugin("a.first", "a:first")) / "plugin-index.json"
    )
    first.write_bytes(b"old")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (ROOT, tmp_path)))}
    command = [sys.executable, "-c"]
    paused = tmp_path / "writer_waiting"
    checking = tmp_path / "checker_started"
    writer_script = """
import sys
from pathlib import Path
from app.core.plugins.package_build import build_indexes
root, marker = map(Path, sys.argv[1:])
replace = Path.replace
def pause(self, target):
    if target.parent.name == "notes":
        marker.touch()
        sys.stdin.readline()
    return replace(self, target)
Path.replace = pause
build_indexes(root, root.name)
"""
    checker_script = """
import sys
from pathlib import Path
from app.core.plugins.package_build import build_indexes
root, marker = map(Path, sys.argv[1:])
marker.touch()
build_indexes(root, root.name, check=True)
"""

    def wait_for_marker(marker: Path, process: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + 15
        while not marker.exists():
            assert process.poll() is None and time.monotonic() < deadline, marker
            time.sleep(0.02)

    writer = subprocess.Popen(
        [*command, writer_script, str(root), str(paused)], env=env, stdin=subprocess.PIPE
    )
    try:
        wait_for_marker(paused, writer)
        assert json.loads(first.read_bytes())["info"]["id"] == "a.first"
        assert index.read_bytes() == b"old"
        checker = subprocess.Popen(
            [*command, checker_script, str(root), str(checking)], env=env, stderr=subprocess.PIPE
        )
        try:
            wait_for_marker(checking, checker)
            with pytest.raises(subprocess.TimeoutExpired):
                checker.wait(timeout=0.25)
            if kill_owner:
                writer.kill()
            writer.communicate(input=None if kill_owner else b"continue\n", timeout=10)
            _, error = checker.communicate(timeout=10)
            if kill_owner:
                assert checker.returncode != 0 and b"Rebuild plugin index" in error
                assert index.read_bytes() == b"old"
            else:
                assert writer.returncode == 0 and checker.returncode == 0, error
        finally:
            checker.kill()
            checker.wait(timeout=10)
    finally:
        writer.kill()
        writer.wait(timeout=10)
    build_indexes(root, root.name)
    build_indexes(root, root.name, check=True)
    assert json.loads(index.read_bytes())["info"]["id"] == "example.note"


@pytest.mark.parametrize("failure", ["schema", "replace"])
def test_build_failure_keeps_existing_indexes_and_removes_new_ones(
    custom_sources: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = custom_sources
    existing = write_plugin(root, "alpha", shortcode_plugin("a.note", "a:note"))
    created = write_plugin(root, "beta", shortcode_plugin("b.note", "b:note"))
    last = shortcode_plugin("z.note", "z:note")
    if failure == "schema":
        last = """from pydantic import BaseModel
from app.plugin_sdk import define_plugin, TaskDefinition
class Params(BaseModel):
    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        raise ValueError("invalid author schema")
def setup(registry):
    registry.tasks.register(
        TaskDefinition("z.note.job", "Job", "app.plugins.z:job", parameters=Params)
    )
plugin = define_plugin(id="z.note", title="Last", setup=setup)
"""
    broken = write_plugin(root, "gamma", last)
    prior = existing / "plugin-index.json"
    prior.write_bytes(b"last known-good release\r\n")
    if failure == "replace":
        replace = Path.replace

        def fail_final_swap(self: Path, target: Path) -> Path:
            if target == broken / "plugin-index.json":
                raise OSError("injected rename failure")
            return replace(self, target)

        monkeypatch.setattr(Path, "replace", fail_final_swap)
    with pytest.raises(ValueError) as error:
        build_indexes(root, root.name)
    assert "z.note" in str(error.value) and str(broken) in str(error.value)
    assert ("invalid author schema" if failure == "schema" else "injected rename failure") in str(
        error.value
    )
    if failure == "schema":
        assert "z.note.job" in str(error.value)
    assert prior.read_bytes() == b"last known-good release\r\n"
    assert not (created / "plugin-index.json").exists()
    assert not (broken / "plugin-index.json").exists()
    assert not list(root.rglob(".plugin-index-*"))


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
    write_plugin(extensions, "custom_note", guide_plugin())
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


def test_guide_single_file_build_check_and_registration_preview(guide_checkout: Path) -> None:
    root = guide_checkout
    folder = root / "app/plugins/custom_note"
    assert list(folder.iterdir()) == [folder / "plugin.py"]
    built = run_tool(root, "build_plugin_indexes")
    assert built.returncode == 0, built.stderr
    checked = run_tool(root, "build_plugin_indexes", "--check")
    assert checked.returncode == 0, checked.stderr
    preview = run_tool(root, "register_backend_plugins")
    assert preview.returncode == 0 and "example.note 1.0.0: 1 shortcodes" in preview.stdout
    duplicate = folder.with_name("second_copy")
    shutil.copytree(folder, duplicate)
    duplicated = run_tool(root, "register_backend_plugins")
    assert duplicated.returncode != 0
    assert all(term in duplicated.stderr for term in ("example.note", str(folder), str(duplicate)))
    shutil.rmtree(duplicate)
    release = folder / "plugin-index.json"
    old = release.read_bytes()
    release.write_bytes(b"{}")
    mismatch = run_tool(root, "build_plugin_indexes", "--check")
    assert mismatch.returncode != 0 and "example.note" in mismatch.stderr
    assert str(folder) in mismatch.stderr and release.read_bytes() == b"{}"
    release.write_bytes(old)
    with (folder / "plugin.py").open("a", encoding="utf-8") as source:
        source.write("\nraise RuntimeError('must not run during registration')\n")
    stale = run_tool(root, "register_backend_plugins")
    assert stale.returncode != 0
    assert "custom_note" in stale.stderr and "example.note" in stale.stderr
    assert "must not run during registration" not in stale.stderr
    assert release.read_bytes() == old


def install_independent_note(checkout: Path, sources: Path) -> Path:
    # Its author built a valid release without the other manufacturer's package.
    source = (
        'if __name__.startswith("app.plugins."):\n'
        '    raise RuntimeError("registration must not import this package")\n'
        + shortcode_plugin("vendor.note", "example:note")
    )
    package = write_plugin(sources, "vendor_note", source)
    build_indexes(sources, sources.name)
    installed = checkout / "app/plugins/vendor_note"
    shutil.copytree(package, installed)
    return installed


def test_deployment_keeps_catalog_when_release_index_is_missing(test_settings: Settings) -> None:
    session = AsyncMock()
    catalog = loader.PluginCatalog((), ("local_plugin",))
    with patch("app.modules.settings.backend_plugins.plugin_catalog", return_value=catalog):
        with pytest.raises(ValueError, match="local_plugin"):
            asyncio.run(install_backend_plugins(session, test_settings))
        assert not asyncio.run(
            install_backend_plugins(session, test_settings, keep_catalog_on_plugin_error=True)
        )
    assert not session.mock_calls


def test_registration_rechecks_separately_compiled_release_ownership(
    guide_checkout: Path, custom_sources: Path
) -> None:
    built = run_tool(guide_checkout, "build_plugin_indexes")
    assert built.returncode == 0, built.stderr
    vendor = install_independent_note(guide_checkout, custom_sources)
    preview = run_tool(guide_checkout, "register_backend_plugins")
    assert preview.returncode == 1
    expected = (
        "example:note",
        "example.note",
        "vendor.note",
        str(vendor),
        str(vendor.with_name("custom_note")),
    )
    assert all(term in preview.stderr for term in expected)
    assert "must not import" not in preview.stderr


def test_guide_single_file_registers_disabled_and_idempotently(
    guide_checkout: Path, custom_sources: Path, disposable_postgres: str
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
    install_independent_note(guide_checkout, custom_sources)
    conflicting = run_tool(
        guide_checkout, "register_backend_plugins", "--apply", database=disposable_postgres
    )
    assert conflicting.returncode == 1 and "Duplicate backend shortcode name" in conflicting.stderr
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
                assert entry["shortcodes"][0]["source"]["name"] == "example:note"
        finally:
            await db.close()

    asyncio.run(inspect_site())
