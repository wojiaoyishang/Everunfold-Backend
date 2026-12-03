"""Retired demo routes cannot be restored by old instance configuration."""

from uuid import UUID

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.entrypoints.api import create_app


def test_retired_demo_routes_are_unavailable_with_legacy_config(test_settings: Settings) -> None:
    settings = Settings.model_validate(
        {**test_settings.model_dump(), "reader_preview": {"enabled": True}}
    )
    assert "reader_preview" not in settings.model_dump()
    with TestClient(create_app(settings)) as client:
        for path in ["identity", f"metrics?ids={UUID(int=1)}"]:
            response = client.get(f"/v1/reader-preview/{path}")
            assert response.status_code == 404
            assert response.json()["success"] is False

        for ids in [[], ["not-a-uuid"], [str(UUID(int=n)) for n in range(21)]]:
            request = client.get("/v1/reader/metrics", params=[("ids", id_) for id_ in ids])
            assert request.status_code == 422
