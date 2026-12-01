"""HTML/CSS compilation boundaries, independent of a live site."""

import uuid

import pytest
from pydantic import ValidationError

from app.modules.content.text_preview import content_preview
from app.modules.settings.publishing_preferences import WritingPreferences
from app.modules.shortcodes.compiler import compile_shortcode
from app.modules.shortcodes.registry import builtin_catalog
from app.modules.shortcodes.schemas import ShortcodeCatalog, ShortcodeParameter, ShortcodeSource
from app.plugins.glossary.content_matching import searchable_source

IDENTITY = str(uuid.uuid4())


def test_glossary_explanations_do_not_appear_in_excerpts_or_automatic_matches() -> None:
    body = [
        {
            "content": (
                '前文 {{< glossary title="备注 >}}" >}}可见文字'
                '{{< glossary-popup format="html" >}}<p>隐藏说明</p>'
                "{{< glossary >}}隐藏触发{{< glossary-popup >}}嵌套说明"
                "{{< /glossary-popup >}}{{< /glossary >}}"
                "{{< /glossary-popup >}}{{< /glossary >}} 后文"
            )
        }
    ]
    assert content_preview(body) == "前文 可见文字 后文"
    assert searchable_source(body) == "前文 可见文字 后文"


def test_shortcode_depth_defaults_and_serializes_custom_limits() -> None:
    assert WritingPreferences().shortcode_max_depth == 32
    assert "shortcode_max_depth" not in WritingPreferences().model_dump()
    assert ShortcodeCatalog(items=[], settings_revision=1).shortcode_max_depth == 32
    assert (
        ShortcodeCatalog(items=[], settings_revision=1, shortcode_max_depth=64).model_dump()[
            "shortcode_max_depth"
        ]
        == 64
    )
    for invalid in (0, 65, 2.5):
        with pytest.raises(ValidationError):
            WritingPreferences.model_validate({"shortcode_max_depth": invalid})


def source(**values: object) -> ShortcodeSource:
    return ShortcodeSource.model_validate(
        {
            "name": "custom:reading-tip",
            "title": "阅读提示",
            "kind": "container",
            "parameters": [{"name": "title", "label": "标题", "default": "提示"}],
            "html": '<section class="card"><h3>{{ title }}</h3><div>{{ content }}</div></section>',
            "css": "& {padding:1em}.card > h3, .card p {color:var(--text-color)}",
            **values,
        }
    )


def test_compiler_scopes_html_and_every_selector_with_one_stable_identity() -> None:
    result = compile_shortcode(source(), IDENTITY, 3)
    assert result.scope in result.html
    assert "{{title}}" in result.html and "{{content}}" in result.html
    assert f".{result.scope}{{padding:1em;}}" in result.css
    assert (
        f".{result.scope} .{result.scope}-card > h3,.{result.scope} .{result.scope}-card p"
        in result.css
    )
    assert compile_shortcode(source(), IDENTITY, 4).scope == result.scope
    assert all(not item.editable and item.origin == "backend" for item in builtin_catalog())


@pytest.mark.parametrize(
    "html",
    [
        "<script>alert(1)</script>{{content}}",
        '<img src="javascript:alert(1)">{{content}}',
        '<div onclick="alert(1)">{{content}}</div>',
        '<div style="color:red">{{content}}</div>',
        "<div>{{unknown}}{{content}}</div>",
        '<div title="{{content}}">{{content}}</div>',
        "<div>{{content}}{{content}}</div>",
        "<div>{{content}}</p>",
        '<div class="{{title}}">{{content}}</div>',
        '<a href="{{title}}">link</a>{{content}}',
        "<div>{{content}}</div><!DOCTYPE html>",
    ],
)
def test_unsafe_or_ambiguous_html_is_rejected_without_rewriting_sources(html: str) -> None:
    with pytest.raises(ValueError):
        compile_shortcode(source(html=html), IDENTITY, 1)


@pytest.mark.parametrize(
    "css",
    [
        '@import "https://example.test/a.css";',
        "@font-face {font-family:x;src:url(x)}",
        ".x{background:u\\72l(https://example.test)}",
        ".x{width:expression(alert(1))}",
        "& + body {color:red}",
        "& ~ p {display:none}",
        "&:hover + p {color:red}",
        ".x{position:fixed}",
        ".x{z-index:999999}",
        ".x{bad}",
        ".x{color:red;& .y {color:blue}}",
        '@media all {@import "x";}',
    ],
)
def test_css_cannot_escape_its_component_or_load_external_code(css: str) -> None:
    with pytest.raises(ValueError):
        compile_shortcode(source(css=css), IDENTITY, 1)


def test_media_at_rules_and_html_style_termination_are_bounded() -> None:
    result = compile_shortcode(
        source(
            css=(
                "@media (max-width: 600px) {.card{padding:.5em}} "
                '.card:after{content:"</style><script>bad</script>"}'
            )
        ),
        IDENTITY,
        1,
    )
    assert "</style" not in result.css and "\\3c " in result.css
    assert f".{result.scope} .{result.scope}-card" in result.css


def test_parameter_defaults_and_contexts_are_validated() -> None:
    with pytest.raises(ValueError):
        ShortcodeParameter(name="content", label="body")
    with pytest.raises(ValueError):
        ShortcodeParameter(name="n", label="n", type="number", default="NaN")
    with pytest.raises(ValueError):
        ShortcodeParameter(name="type", label="t", type="select", default="bad", options=["info"])
    result = compile_shortcode(
        source(
            parameters=[
                {"name": "url", "label": "地址", "type": "url", "default": "https://example.test"}
            ],
            html='<a href="{{url}}">打开</a><div>{{content}}</div>',
        ),
        IDENTITY,
        1,
    )
    assert 'href="{{url}}"' in result.html
    with pytest.raises(ValueError):
        compile_shortcode(
            source(
                parameters=[
                    {
                        "name": "url",
                        "label": "地址",
                        "type": "url",
                        "default": "javascript:alert(1)",
                    }
                ],
                html='<a href="{{url}}">打开</a><div>{{content}}</div>',
            ),
            IDENTITY,
            1,
        )


def test_compiler_keeps_javascript_separate_from_markup() -> None:
    javascript = 'root.querySelector("h3").textContent = rootSelector;'
    result = compile_shortcode(source(javascript=javascript), IDENTITY, 1)
    assert result.javascript == javascript
    assert javascript not in result.html
    assert javascript not in result.css


def test_region_projection_discards_protected_text_and_author_credentials() -> None:
    from app.modules.shortcodes.regions import split_regions

    credential = str(uuid.uuid4())
    source_text = (
        "public introduction\n"
        "{{< reply-only >}}approved readers only{{< /reply-only >}}"
        f'{{{{< password-area credential="{credential}" >}}}}hidden chapter'
        "{{< /password-area >}}\n"
        "public conclusion"
    )
    public, fragments = split_regions(source_text, "markdown")
    assert public.startswith("public introduction")
    assert public.endswith("public conclusion")
    assert credential not in public and "credential=" not in public
    assert "approved readers only" not in public and "hidden chapter" not in public
    assert [fragment.body for fragment in fragments] == ["approved readers only", "hidden chapter"]
    assert fragments[0].credential is None
    assert str(fragments[1].credential) == credential
    assert all(f'region="{fragment.id}"' in public for fragment in fragments)


@pytest.mark.parametrize(
    "text",
    [
        "{{< reply-only >}}secret",
        "{{< /reply-only >}}secret",
        "{{< reply-only >}}secret{{< /password-area >}}",
        '{{< password-area password="private" >}}secret{{< /password-area >}}',
        "{{< reply-only >}}secret{{< reply-only >}}nested{{< /reply-only >}}{{< /reply-only >}}",
        "{{< reply-only>}}secret{{< /reply-only",
    ],
)
def test_region_projection_rejects_unpaired_or_ambiguous_syntax(text: str) -> None:
    from app.modules.auth.service import AuthFailure
    from app.modules.shortcodes.regions import split_regions

    with pytest.raises(AuthFailure) as caught:
        split_regions(text, "markdown")
    assert caught.value.status == 422
    assert "secret" not in caught.value.message
