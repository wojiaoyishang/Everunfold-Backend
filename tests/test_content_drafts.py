"""Registration, public/private contract separation and bounded stable block identity."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.modules.content.content_paths import title_path
from app.modules.content.draft_schemas import DraftBlock, DraftFields
from app.modules.content.editor_schema import EditorSettings
from app.modules.content.text_preview import content_preview
from app.modules.content.type_registry import ContentTypeRegistry, content_types
from tools.export_content_admin_contract import build_schema


def test_content_registration_and_authoritative_contract() -> None:
    definitions = content_types.all()
    assert [item.id for item in definitions] == ["article", "shuoshuo"]
    assert definitions[0].title_required and not definitions[1].title_required
    assert content_types.get("page") is None
    with pytest.raises(ValueError, match="Duplicate"):
        ContentTypeRegistry([definitions[0], definitions[0]])
    custom = definitions[0].model_copy(update={"id": "journal", "owner": "test"})
    assert ContentTypeRegistry([*definitions, custom]).get("journal") == custom
    source = Path(__file__).resolve().parents[1] / "contracts/content-admin-v1.schema.json"
    assert json.loads(source.read_text(encoding="utf-8")) == build_schema()


def test_stable_unique_blocks_and_payload_bounds() -> None:
    block = DraftBlock(id=uuid4(), content="正文")
    assert DraftFields(body=[block]).body[0].id == block.id
    assert DraftFields(body=[]).body == []
    with pytest.raises(ValidationError):
        DraftFields(body=[block, block])
    with pytest.raises(ValidationError):
        DraftFields(body=[DraftBlock(id=uuid4(), content="") for _ in range(129)])
    with pytest.raises(ValidationError):
        DraftFields(body=[DraftBlock(id=uuid4(), content="x" * 80_000) for _ in range(3)])


def test_title_paths_and_plain_previews() -> None:
    assert title_path("今天 散步？", uuid4()) == "/今天-散步.html"
    assert (
        content_preview(
            [
                {
                    "content": "## 标题\n<p>文字 &amp; [链接](https://example.test)</p><script>hidden()</script>"
                }
            ]
        )
        == "标题 文字 & 链接"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "//host/x",
        "/admin/x",
        "/category/x",
        "/a/../b",
        "/a?x=1",
        "/a#x",
        "/%2561dmin/x",
        "/a\\b",
        "/a//b",
    ],
)
def test_editor_rejects_unsafe_or_owned_routes(path: str) -> None:
    with pytest.raises(ValidationError):
        EditorSettings(path=path)


def test_editor_normalizes_terms_and_preserves_block_formats() -> None:
    settings = EditorSettings(path="/%E6%B5%8B%E8%AF%95.html", tags=[" Python ", "python", "日常"])
    assert settings.path == "/测试.html" and settings.tags == ["Python", "日常"]
    with pytest.raises(ValidationError):
        EditorSettings.model_validate({"display_published_at": "2026-11-01T12:00"})
    blocks = [
        DraftBlock(id=uuid4(), type="html", content="<p>保留</p>"),
        DraftBlock(id=uuid4(), content="正文"),
    ]
    assert DraftFields(body=blocks).body == blocks


def test_custom_article_permalink_preserves_prefix_and_rejects_reserved_templates() -> None:
    from datetime import UTC, datetime

    from app.modules.settings.publishing_preferences import WritingPreferences

    template = WritingPreferences(permalink="/notes/%year%/%monthnum%/%postname%").permalink
    assert (
        title_path(
            "A new post",
            uuid4(),
            prefix="/en",
            template=template,
            date=datetime(2026, 11, 1, tzinfo=UTC),
        )
        == "/en/notes/2026/11/A-new-post"
    )
    for invalid in ("/%year%", "/admin/%postname%", "/%postname%/%unknown%", "//%postname%"):
        with pytest.raises(ValidationError):
            WritingPreferences(permalink=invalid)
