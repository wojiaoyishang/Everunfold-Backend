from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.plugins import asset_routes
from app.core.plugins.assets import asset_url, delivery_asset_url, plugin_root
from app.core.plugins.loader import directory_digest
from app.modules.shortcodes.compiler import compile_shortcode
from app.modules.shortcodes.schemas import ShortcodeSource


def test_backend_plugin_static_assets(tmp_path, monkeypatch):
    folder = tmp_path / "package"
    assets = folder / "assets" / "files"
    assets.mkdir(parents=True)
    (folder / "plugin.py").write_text("raise RuntimeError('not imported')")
    (folder / "muse.db").write_text("private")
    (assets / "escape.pdf").symlink_to(folder / "muse.db")
    (assets / ".private").write_text("private")
    (assets / "guide.pdf").write_bytes(b"manual")
    build = directory_digest(folder)
    (assets / "guide.pdf").write_bytes(b"manual updated")
    assert directory_digest(folder) == build
    assert plugin_root(str(folder / "module.py")) == folder
    monkeypatch.setattr(
        asset_routes,
        "plugin_catalog",
        lambda: SimpleNamespace(
            directory=lambda plugin_id: folder,
            plugins=[SimpleNamespace(info=SimpleNamespace(id="test.assets"))],
        ),
    )
    app = FastAPI()
    app.include_router(asset_routes.router)
    client = TestClient(app)
    base = "/plugin-assets/test.assets/"
    url = base + "files/guide.pdf"
    response = client.get(url)
    assert response.content == b"manual updated"
    assert response.headers["content-disposition"] == 'attachment; filename="guide.pdf"'
    assert response.headers["cache-control"] == "public, max-age=300"
    assert client.head(url).content == b""
    assert client.get(url, headers={"Range": "bytes=0-2"}).content == b"man"
    assert (
        client.get(
            url, headers={"If-Modified-Since": response.headers["last-modified"]}
        ).status_code
        == 304
    )
    for invalid in (
        "files",
        "files/.private",
        "files/escape.pdf",
        "muse.db",
        "files/%2e%2e/%2e%2e/muse.db",
    ):
        assert client.get(base + invalid).status_code == 404
    assert client.get("/plugin-assets/test.unknown/files/guide.pdf").status_code == 404
    assert client.get("/v1/extensions/artwork/test.assets/guide.pdf").status_code == 404


def test_asset_origins_and_compiled_shortcode():
    origins = {"backend": "https://api.example.test", "frontend": "https://example.test"}
    assert asset_url("@assets/guide.pdf", "test.assets", origins=origins) == (
        "https://api.example.test/plugin-assets/test.assets/guide.pdf"
    )
    assert asset_url(
        "@plugin-assets/frontend/test.assets/logo.png", "test.assets", origins=origins
    ) == ("https://example.test/plugin-assets/test.assets/logo.png")
    item = compile_shortcode(
        ShortcodeSource(
            name="test:asset", title="Asset", kind="leaf", html='<img src="@assets/logo.png">'
        ),
        "065b6c8e-ba7d-4afc-a28e-57f47fde916b",
        1,
        plugin_id="test.assets",
    )
    assert "@plugin-assets/backend/test.assets/logo.png" in item.html
    assert delivery_asset_url(
        "@plugin-assets/backend/test.assets/logo.png", origins["backend"]
    ) == ("https://api.example.test/plugin-assets/test.assets/logo.png")
