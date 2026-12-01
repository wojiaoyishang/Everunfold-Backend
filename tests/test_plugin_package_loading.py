"""An installed plugin can be described and registered without executing its package."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.jobs.parameters import normalized_parameters, parameters_schema
from app.core.plugins.package_build import build_indexes
from app.core.plugins.packages import read_packages

ROOT = Path(__file__).resolve().parents[1]


def test_process_entrypoints_and_inventory_do_not_import_any_disabled_package(
    tmp_path: Path,
) -> None:
    script = """
import sys
from app.entrypoints import api, worker, scheduler
from app.core.jobs.definitions import definitions
from app.core.jobs.parameters import parameters_schema
from app.core.plugins.loader import plugin_catalog
from app.modules.captcha.providers import provider_catalog
from app.modules.settings.node_management import manage_node
catalog = plugin_catalog()
assert len(catalog.plugins) >= 10 and not catalog.invalid_packages
assert catalog.snapshot() and provider_catalog()
assert any(parameters_schema(task) for _, task in definitions().values())
assert not [name for name in sys.modules if name.startswith("app.plugins.")]
"""
    # Fresh interpreters catch imports hidden by another test's module cache.
    config = tmp_path / "config.toml"
    config.write_text((ROOT / "config.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "CONFIG_FILE": str(config)},
        check=True,
    )


def test_release_index_defers_entry_and_setup_until_first_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lazy_fixture"
    folder = root / "provider"
    folder.mkdir(parents=True)
    marker = tmp_path / "executed"
    (folder / "plugin.py").write_text(
        f"""
from pathlib import Path
from pydantic import BaseModel
from app.plugin_sdk import define_plugin, TaskDefinition
marker = Path({str(marker)!r})
with marker.open("a") as f: f.write("import ")
class Params(BaseModel):
    count: int = 3
def setup(registry):
    with marker.open("a") as f: f.write("setup ")
    registry.tasks.register(TaskDefinition("fixture.tasks.count", "Count",
        "app.plugins.provider.task:count", parameters=Params))
plugin = define_plugin(id="fixture.tasks", title="Count", setup=setup)
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    build_indexes(root, root.name)
    marker.unlink()
    for module in tuple(sys.modules):
        if module == root.name or module.startswith(root.name + "."):
            del sys.modules[module]
    catalog = read_packages(root, root.name)
    snapshot = catalog.snapshot()
    assert snapshot[0]["info"]["tasks"] == ["fixture.tasks.count"]
    task = catalog.plugins[0].tasks[0]
    assert parameters_schema(task)["properties"]["count"]["type"] == "integer"
    assert not marker.exists()
    assert normalized_parameters(task, {"count": 6}) == {"count": 6}
    assert normalized_parameters(task, {}) == {"count": 3}
    assert marker.read_text() == "import setup "
    (folder / "plugin.py").write_text("raise RuntimeError('stale')", encoding="utf-8")
    stale = read_packages(root, root.name)
    assert not stale.plugins and stale.invalid_packages == ("provider",)
