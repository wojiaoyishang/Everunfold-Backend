"""An installed plugin can be described and registered without executing its package."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.jobs.parameters import normalized_parameters, parameters_schema
from app.core.plugins.package_build import check_indexes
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
assert catalog.snapshot() and not provider_catalog({})
assert not any(p.shortcodes or p.captcha or p.tasks or p.routes for p in catalog.plugins)
assert all(not task_id.startswith("example.runtime.") for task_id in definitions())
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
plugin = define_plugin(setup=setup)
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    (folder / "plugin-index.json").write_text(
        json.dumps(
            {"format": 3, "info": {"id": "fixture.tasks", "title": "Count", "version": "1.0.0"}}
        )
    )
    check_indexes(root, root.name)
    assert not marker.exists()
    for module in tuple(sys.modules):
        if module == root.name or module.startswith(root.name + "."):
            del sys.modules[module]
    catalog = read_packages(root, root.name)
    from app.core.plugins.state import CATALOG_KEY, plugin_availability

    snapshot = catalog.snapshot()
    assert snapshot[0]["info"]["tasks"] == []
    assert catalog.plugins[0].tasks == ()
    data = {CATALOG_KEY: snapshot, "extensions": {"enabled_plugins": []}}
    assert not plugin_availability(data, catalog).ready
    assert not marker.exists()
    data["extensions"] = {"enabled_plugins": ["fixture.tasks"]}
    active = plugin_availability(data, catalog).ready["fixture.tasks"]
    (task,) = active.tasks
    assert active.info.tasks == ["fixture.tasks.count"]
    assert active.info.build == catalog.plugins[0].info.build
    assert parameters_schema(task)["properties"]["count"]["type"] == "integer"
    assert normalized_parameters(task, {"count": 6}) == {"count": 6}
    assert normalized_parameters(task, {}) == {"count": 3}
    assert plugin_availability(data, catalog).ready["fixture.tasks"] is active
    assert marker.read_text() == "import setup "
    (folder / "plugin.py").write_text("raise RuntimeError('stale')", encoding="utf-8")
    updated = read_packages(root, root.name)
    assert updated.plugins[0].info.build != active.info.build
    assert not plugin_availability(data, updated).ready
