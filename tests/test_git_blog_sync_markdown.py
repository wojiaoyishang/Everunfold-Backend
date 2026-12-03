import pytest

from app.plugins.git_blog_sync.markdown import parse_markdown

MEDIA = "site://media/37d16f76-8b9e-4422-aca4-23779623bb17"


def test_preserves_source_and_only_changes_relative_destinations() -> None:
    source = (
        "# 示例 ##\r\n\r\n正文 **粗体**  \r\n"
        '![a [b]](<../images/a b.png> "title")\r\n'
        "[![第二处](../images/a%20b.png?v=2)](https://example.com/manual)\r\n"
        "![c](icon(1).png)\r\n![d](icon\\(1\\).png)\r\n"
    )
    doc = parse_markdown(source, "docs/post.md")
    assert doc.title == "示例"
    assert doc.body == source
    assert doc.images == ("images/a b.png", "docs/icon(1).png")
    assert doc.render(dict.fromkeys(doc.images, MEDIA)) == (
        "# 示例 ##\r\n\r\n正文 **粗体**  \r\n"
        f'![a [b]](<{MEDIA}> "title")\r\n'
        f"[![第二处]({MEDIA})](https://example.com/manual)\r\n"
        f"![c]({MEDIA})\r\n![d]({MEDIA})\r\n"
    )


def test_skips_code_comments_and_ordinary_links_in_readmes() -> None:
    source = """```markdown
# Ignore
![demo](sample.png)
```

    ![indent](skip.png)
> ~~~
> <img src="quoted-code.png">
> ~~~

<!--
# Hidden
![comment](skip.png)
-->
``literal ` ![code](skip.png) ``
<pre><img src='code.png'></pre>
[manual](file.png)  \\![escaped](none.png)
实际标题
========
"""
    doc = parse_markdown(source, "README.md")
    assert doc.title == "实际标题"
    assert doc.images == ()
    assert doc.render({}) == source


def test_reference_images_preserve_ordinary_links_sharing_their_definition() -> None:
    source = """[Photo]: <img/logo two.webp> "tooltip"

![Logo][photo]  [ordinary link][Photo]
![Photo][] / ![photo]
![missing][no definition]
"""
    doc = parse_markdown(source, "guide.md")
    assert doc.title == "guide"
    assert doc.images == ("img/logo two.webp",)
    assert doc.render({"img/logo two.webp": MEDIA}) == (
        '[Photo]: <img/logo two.webp> "tooltip"\n\n'
        f'![Logo]({MEDIA} "tooltip")  [ordinary link][Photo]\n'
        f'![Photo]({MEDIA} "tooltip") / ![photo]({MEDIA} "tooltip")\n'
        "![missing][no definition]\n"
    )


def test_only_img_src_attributes_are_rewritten() -> None:
    source = (
        """<IMG alt="x src='wrong.png' >" SRC="fig&amp;1.png" width="55">"""
        "\n<img src='./fig&amp;1.png'> <img src=icon.png>\n"
        """<a title="![skip](wrong.png)" href="guide.html">Manual</a>"""
    )
    doc = parse_markdown(source, "books/a.md")
    assert doc.images == ("books/fig&1.png", "books/icon.png")
    rendered = doc.render(dict.fromkeys(doc.images, MEDIA))
    assert f'SRC="{MEDIA}" width="55"' in rendered
    assert f"<img src='{MEDIA}'> <img src={MEDIA}>" in rendered
    assert 'title="![skip](wrong.png)"' in rendered


@pytest.mark.parametrize(
    "value",
    [
        "https://assets.example/p.png",
        "//cdn.example/p.png",
        "site://media/id",
        "data:image/png;base64,AAAA",
        "/site/image.png",
        "#figure",
        "?size=2",
    ],
)
def test_non_repository_destinations_are_untouched(value: str) -> None:
    source = f"![example]({value})"
    doc = parse_markdown(source, "nested/readme.md")
    assert doc.images == ()
    assert doc.render({}) == source


@pytest.mark.parametrize("value", ["../../logo.png", "%2e%2e/%2e%2e/logo.png", "%2Fabsolute.png"])
def test_repository_escape_is_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="图片路径"):
        parse_markdown(f"![logo]({value})", "docs/article.md")


def test_fenced_examples_with_containers_and_comments_do_not_hide_later_articles() -> None:
    source = """<!--
```
# Hidden
-->
> ```md
> ![example](hidden.png)

- ```text
  ![example](hidden.png)
  ```

# Actual
![image](visible.png)
"""
    doc = parse_markdown(source, "a.md")
    assert doc.title == "Actual"
    assert doc.images == ("visible.png",)


def test_html_looking_examples_inside_image_titles_and_alt_text_are_literal() -> None:
    source = """![<img src='../../out.png'>](pic.png "Example: <img src='../../out.png'>")

[photo]: pic.png "Example: <img src='../out.png'>"
![photo]
"""
    doc = parse_markdown(source, "a.md")
    assert doc.images == ("pic.png",)
    rendered = doc.render({"pic.png": MEDIA})
    assert f']({MEDIA} "Example:' in rendered
    assert "<img src='../../out.png'>" in rendered


def test_a_link_may_wrap_an_image_but_illustrations_in_link_titles_are_ignored() -> None:
    source = """[![logo](pic.png)](docs/guide.md "example ![ignore](../../outside.png)")
[ordinary](docs/a.md "Example <img src='../../outside.png'>")
[ref]: page.md "example ![ignore](../../outside.png)"
"""
    doc = parse_markdown(source, "a.md")
    assert doc.images == ("pic.png",)
    assert doc.render({"pic.png": MEDIA}) == source.replace("](pic.png)", f"]({MEDIA})")
