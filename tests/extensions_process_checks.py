"""Runtime activation through real replicas and the durable settings receiver."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2 as httpx


def check_extensions(
    client: Any,
    csrf: Any,
    cookies: Any,
    api_a: str,
    api_b: str,
    wait_for: Any,
    node_id: str,
    epoch: str,
    directory: Path,
    token: str,
) -> None:
    origin = "http://127.0.0.1:3000"
    identity = str(uuid4())
    inventory = {
        "protocol": "extensions-1",
        "management": {
            "source_epoch": epoch,
            "server_allowed": [],
            "expected_workers": 1,
            "workers": [],
        },
        "themes": [
            {"id": "argon", "title": "Argon", "recommended_plugins": ["extension.p0"]},
            {
                "id": "paper",
                "title": "Paper",
                "parent": "argon",
                "preview": "/themes/paper.svg",
                "description": "Minimal theme",
                "author": {"name": "Everunfold", "url": "https://example.test/author"},
                "repository": "https://example.test/source",
                "license": "Test license",
            },
        ],
        "plugins": [
            {
                "id": "extension.p0",
                "title": "Runtime P0",
                "build": "b" * 64,
                "page_ids": ["extension.p0"],
            }
        ],
        "pages": {
            "protocol": "pages-1",
            "pages": [
                {
                    "id": "extension.p0",
                    "version": "1.0.0",
                    "title": "Extension P0",
                    "path": "/extension-p0",
                }
            ],
        },
    }
    assert httpx.get(api_a + "/v1/admin/extensions").status_code == 401
    assert client.post(f"/internal/extensions/{node_id}", json=inventory).status_code == 403

    def register(base: str) -> httpx.Response:
        return httpx.post(
            base + f"/internal/extensions/{node_id}",
            json=inventory,
            headers={"Authorization": "Bearer " + token},
            timeout=10,
        )

    assert register(api_a).status_code == 200
    deployed = client.get("/v1/admin/extensions")
    assert deployed.status_code == 200 and "no-store" in deployed.headers["cache-control"]
    assert deployed.json()["data"]["nodes"][0]["inventory"]["plugins"][0]["id"] == "extension.p0"
    argon, paper = deployed.json()["data"]["nodes"][0]["inventory"]["themes"]
    assert argon["recommended_plugins"] == ["extension.p0"]
    assert paper["recommended_plugins"] is None
    assert paper["preview"] == "/themes/paper.svg" and paper["author"]["name"] == "Everunfold"
    artwork = [plugin for plugin in deployed.json()["data"]["backend_plugins"] if plugin["preview"]]
    assert {"example.cards", "core.basic-shortcodes"} <= {plugin["id"] for plugin in artwork}
    for plugin in artwork:
        preview = plugin["preview"]
        assert preview.endswith(f"/plugin-assets/{plugin['id']}/preview.webp")
        cover = httpx.get(api_b + urlsplit(preview).path)
        assert cover.status_code == 200 and cover.headers["content-type"] == "image/webp"
        assert cover.headers["cache-control"] == "public, max-age=300"
    assert httpx.get(api_b + "/plugin-assets/example.cards/plugin.py").status_code == 404

    # Shared settings are insufficient until this receiver reports the enabled build.
    def activate(enabled: bool) -> None:
        policy = client.get(f"/v1/admin/frontend-nodes/{node_id}/cache-policy").json()["data"]
        saved = client.patch(
            f"/v1/admin/frontend-nodes/{node_id}/plugins/extension.p0",
            headers=csrf,
            json={
                "source_epoch": epoch,
                "expected_revision": policy["revision"],
                "expected_build": "b" * 64,
                "enabled": enabled,
            },
        )
        assert saved.status_code == 200, saved.text
        inventory["management"]["workers"] = [
            {
                "count": 1,
                "revision": saved.json()["data"]["revision"],
                "services": [],
                "enabled": ["extension.p0"] if enabled else [],
                "builds": {"extension.p0": "b" * 64} if enabled else {},
            }
        ]
        assert register(api_b).status_code == 200

    state = client.get("/v1/admin/settings").json()["data"]
    value = copy.deepcopy(state["value"])
    assert "extension.p0" not in value["extensions"]["enabled_plugins"]
    value["extensions"]["enabled_plugins"].append("extension.p0")
    activated = client.patch(
        "/v1/admin/settings",
        json={"expected_revision": state["revision"], "value": value},
        headers=csrf,
    )
    assert activated.status_code == 200, activated.text
    assert not next(
        item
        for item in client.get("/v1/admin/pages/types").json()["data"]["items"]
        if item["id"] == "extension.p0"
    )["available"]
    activate(True)
    page_type = next(
        item
        for item in client.get("/v1/admin/pages/types").json()["data"]["items"]
        if item["id"] == "extension.p0"
    )
    assert page_type["available"] and page_type["page_count"] == 0
    applied_page = client.post(
        "/v1/admin/pages/save",
        json={
            "id": identity,
            "type_id": page_type["id"],
            "expected_revision": 0,
            "operation_id": str(uuid4()),
            "value": {"title": "Extension P0", "path": "/extension-p0", "enabled": True},
            "apply": True,
        },
        headers=csrf,
    )
    assert applied_page.status_code == 200, applied_page.text
    before = applied_page.json()["data"]

    def listed() -> dict[str, Any]:
        return next(
            row
            for row in client.get("/v1/admin/pages").json()["data"]["items"]
            if row["id"] == identity
        )

    def usage() -> None:
        result = client.post(
            "/v1/admin/extensions/usage", json={"plugin_ids": ["extension.p0"]}, headers=csrf
        )
        assert result.status_code == 200, result.text
        assert result.json()["data"]["plugins"][0]["applied_pages"] == 1

    assert listed()["available"]
    usage()
    state = client.get("/v1/admin/settings").json()["data"]
    value = copy.deepcopy(state["value"])
    value["extensions"]["theme"] = "missing"
    result = client.patch(
        "/v1/admin/settings",
        json={"expected_revision": state["revision"], "value": value},
        headers=csrf,
    )
    assert result.status_code == 422 and result.json()["code"] == 42298
    assert client.get("/v1/admin/settings").json()["data"]["revision"] == state["revision"]
    value["extensions"]["theme"] = "paper"
    value["extensions"]["enabled_plugins"].remove("extension.p0")
    payload = {"expected_revision": state["revision"], "value": value}

    def save(base: str) -> httpx.Response:
        return httpx.patch(
            base + "/v1/admin/settings",
            json=payload,
            cookies=cookies,
            headers={**csrf, "Origin": origin},
            timeout=10,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [api_a, api_b]))
    assert sorted(result.status_code for result in results) == [200, 409]
    activate(False)
    after = client.get(f"/v1/admin/pages/{identity}").json()["data"]
    assert after["available"] is False and after["value"] == before["value"]
    assert not listed()["available"]
    usage()
    revision = state["revision"] + 1
    applied = directory / node_id / epoch / f"public-settings.{revision}.json"
    wait_for(applied.exists)
    assert json.loads(applied.read_text())["value"]["extensions"] == value["extensions"]
    # A fresh inventory report and a re-enable serialize on the same settings lock.
    state = client.get("/v1/admin/settings").json()["data"]
    value["extensions"]["enabled_plugins"].append("extension.p0")
    payload = {"expected_revision": state["revision"], "value": value}
    with ThreadPoolExecutor(max_workers=2) as pool:
        registration = pool.submit(register, api_a)
        enabling = pool.submit(save, api_b)
        assert registration.result().status_code == enabling.result().status_code == 200
    activate(True)
    restored = client.get(f"/v1/admin/pages/{identity}").json()["data"]
    assert restored["available"] is True
    assert restored["value"] == before["value"] and restored["revision"] == before["revision"]
    assert listed()["available"]
    usage()
    wait_for(
        lambda: (
            client.get("/v1/admin/settings").json()["data"]["delivery"][0]["status"] == "applied"
        )
    )
