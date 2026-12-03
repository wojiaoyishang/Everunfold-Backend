"""Locate image destinations without rendering or reserializing the article's Markdown."""

import html
import posixpath
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote

_CONTAINER = re.compile(r"^(?: {0,3}>[ \t]?)+")
_H1 = re.compile(r"^ {0,3}#(?!#)[ \t]+(.+?)[ \t]*$")
_REFERENCE = re.compile(r"(?m)^ {0,3}\[((?:\\.|[^\[\]\\\r\n]){1,999})\]:[ \t]*")
_TAG = re.compile(r"""</?[a-zA-Z][\w:-]*(?=[\s/>])(?:[^'"<>]|"[^"]*"|'[^']*')*>""")
_ATTRIBUTE = re.compile(r"""\s+([^\s=/<>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""")
_VERBATIM = re.compile(r"<(pre|code|script|style|textarea)(?=[\s>])", re.I)
_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + r"])")
_MARKUP = re.compile(
    r"(?m)^(?P<quote>(?: {0,3}>[ \t]?)*)(?:(?P<indent> {4}|\t)|"
    r" {0,3}(?:[-+*] |[0-9]{1,9}[.)] )?(?P<fence>`{3,}|~{3,}))|<!--|<|`+"
)
_INLINE_TITLE = re.compile(
    r"""[ \t\r\n]+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^)\\])*\))"""
)
_BLANK = re.compile(r"\r?\n[ \t]*\r?\n")


@dataclass(frozen=True)
class _Image:
    start: int
    end: int
    path: str
    prefix: str = ""
    suffix: str = ""


@dataclass(frozen=True)
class MarkdownArticle:
    title: str
    body: str
    _images: tuple[_Image, ...]

    @property
    def images(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(image.path for image in self._images))

    def render(self, urls: Mapping[str, str]) -> str:
        parts: list[str] = []
        end = 0
        for image in self._images:
            parts.extend(
                (self.body[end : image.start], image.prefix + urls[image.path] + image.suffix)
            )
            end = image.end
        parts.append(self.body[end:])
        return "".join(parts)


def _path(value: str, article_path: str, *, markdown: bool = True) -> str | None:
    value = html.unescape(_ESCAPE.sub(r"\1", value) if markdown else value)
    if not value or value.startswith(("/", "#", "?")) or not value.strip():
        return None
    if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        return None
    decoded = unquote(value.partition("#")[0].partition("?")[0])
    if (
        not decoded
        or decoded.startswith("/")
        or "\\" in decoded
        or any(ord(c) < 32 for c in decoded)
    ):
        raise ValueError("图片路径无效")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(article_path), decoded))
    if path in (".", "..") or path.startswith("../"):
        raise ValueError("图片路径超出了仓库根目录")
    return path


def _escaped(text: str, offset: int) -> bool:
    end = offset
    while offset and text[offset - 1] == "\\":
        offset -= 1
    return (end - offset) % 2 == 1


def _label_end(text: str, offset: int) -> int | None:
    depth = 1
    for i in range(offset + 1, min(len(text), offset + 1001)):
        if text[i] in "[]" and not _escaped(text, i):
            depth += 1 if text[i] == "[" else -1
            if depth == 0:
                return i
    return None


def _destination(text: str, offset: int) -> tuple[int, int, int] | None:
    if offset >= len(text):
        return None
    if text[offset] == "<":
        for i in range(offset + 1, len(text)):
            if text[i] in "\n\r":
                break
            if text[i] == ">" and not _escaped(text, i):
                return offset + 1, i, i + 1
        return None
    end = offset
    depth = 0
    while end < len(text):
        char = text[end]
        if char.isspace() or char in "<>\x00":
            break
        if char == "\\" and end + 1 < len(text) and text[end + 1] in string.punctuation:
            end += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        end += 1
    return (offset, end, end) if end > offset and depth == 0 else None


def _inline_target(text: str, after: int) -> tuple[int, int, int] | None:
    if not text.startswith("(", after):
        return None
    space = re.compile(r"[ \t\n\r]*").match(text, after + 1)
    assert space
    dest = _destination(text, space.end())
    if not dest:
        return None
    start, end, cursor = dest
    title = _INLINE_TITLE.match(text, cursor)
    close = re.compile(r"[ \t\r\n]*\)").match(text, title.end() if title else cursor)
    return (start, end, close.end()) if close else None


def _key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _fence_end(text: str, start: int, run: str, quotes: int) -> int:
    """An unclosed quoted fence ends with its containing blockquote."""
    closing = re.compile(r"[ \t]*" + run[0] + "{" + str(len(run)) + r",}[ \t]*")
    offset = start
    while offset < len(text):
        newline = text.find("\n", offset)
        end = len(text) if newline < 0 else newline + 1
        line = text[offset:end].rstrip("\r\n")
        prefix = _CONTAINER.match(line)
        depth = prefix[0].count(">") if prefix else 0
        if depth < quotes:
            break
        if depth == quotes and closing.fullmatch(line[prefix.end() if prefix else 0 :]):
            return end
        offset = end
    return offset


def _mask_markup(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Record real img attributes and mask code, comments and tags from Markdown scanning."""
    masked = list(text)
    src_spans: list[tuple[int, int]] = []
    offset = 0
    for marker in _MARKUP.finditer(text):
        start = marker.start()
        if start < offset or _escaped(text, start):
            continue
        if marker["fence"] or marker["indent"]:
            newline = text.find("\n", marker.end())
            offset = len(text) if newline < 0 else newline + 1
            if marker["fence"]:
                if marker["fence"][0] == "`" and "`" in text[marker.end() : offset]:
                    offset = marker.end()
                    continue
                offset = _fence_end(text, offset, marker["fence"], marker["quote"].count(">"))
        elif marker[0] == "<!--":
            close = text.find("-->", marker.end())
            offset = len(text) if close < 0 else close + 3
        elif marker[0].startswith("`"):
            close_code = re.compile(r"(?<!`)" + marker[0] + r"(?!`)")
            end = close_code.search(text, marker.end())
            if not end or _BLANK.search(text, marker.end(), end.start()):
                continue
            offset = end.end()
        else:
            tag = _TAG.match(text, start)
            if not tag:
                continue
            offset = tag.end()
            verbatim = _VERBATIM.match(tag[0])
            if verbatim:
                close_tag = re.search(r"</" + verbatim[1] + r"\s*>", text[offset:], re.I)
                offset = len(text) if not close_tag else offset + close_tag.end()
            elif re.match(r"<img(?=[\s/>])", tag[0], re.I):
                for attr in _ATTRIBUTE.finditer(tag[0]):
                    if attr[1].lower() != "src" or attr.lastindex in (None, 1):
                        continue
                    group = attr.lastindex
                    src_spans.append((start + attr.start(group), start + attr.end(group)))
                    break
        masked[start:offset] = re.sub(r"[^\n\r]", "\x00", text[start:offset])
    return "".join(masked), src_spans


def _article_title(text: str, source: str, path: str) -> str:
    lines, originals = text.splitlines(), source.splitlines()
    for index, line in enumerate(lines):
        atx = _H1.fullmatch(line)
        if atx:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", originals[index][atx.start(1) :]).strip()
            if title:
                return title[:200]
        if index and re.fullmatch(r" {0,3}=+[ \t]*", line):
            previous = lines[index - 1].strip()
            if previous and "\x00" not in previous and previous[0] not in "#>":
                return originals[index - 1].strip()[:200]
    return PurePosixPath(path).stem[:200]


def parse_markdown(source_text: str, path: str) -> MarkdownArticle:
    text, src_spans = _mask_markup(source_text)
    images: list[_Image] = []
    # The label of an ordinary link can contain an image. Its destination and title cannot.
    literal = bytearray(len(text))
    definitions: dict[str, tuple[str, str]] = {}
    for match in _REFERENCE.finditer(text):
        dest = _destination(source_text, match.end())
        if dest:
            start, end, after = dest
            title = _INLINE_TITLE.match(source_text, after)
            stop = title.end() if title else after
            literal[match.start() : stop] = b"\x01" * (stop - match.start())
            definitions.setdefault(
                _key(match[1]), (source_text[start:end], title[0] if title else "")
            )

    for opening in re.finditer(r"(?<!!)\[", text):
        if literal[opening.start()] or _escaped(text, opening.start()):
            continue
        label_end = _label_end(text, opening.start())
        if label_end is not None and (target := _inline_target(source_text, label_end + 1)):
            stop = target[2]
            literal[label_end + 1 : stop] = b"\x01" * (stop - label_end - 1)

    consumed = 0
    for marker in re.finditer(r"!\[", text):
        if marker.start() < consumed or literal[marker.start()] or _escaped(text, marker.start()):
            continue
        alt_end = _label_end(text, marker.start() + 1)
        if alt_end is None:
            continue
        after = alt_end + 1
        if text.startswith("(", after):
            target = _inline_target(source_text, after)
            if not target:
                continue
            start, end, stop = target
            literal[marker.start() : stop] = b"\x01" * (stop - marker.start())
            resolved = _path(source_text[start:end], path)
            if resolved:
                images.append(_Image(start, end, resolved))
            consumed = stop
        else:
            label = source_text[marker.end() : alt_end]
            end = after
            if text.startswith("[", after):
                ref = _label_end(text, after)
                if ref is None:
                    continue
                label = source_text[after + 1 : ref] or label
                end = ref + 1
            if (reference := definitions.get(_key(label))) is not None:
                literal[marker.start() : end] = b"\x01" * (end - marker.start())
                resolved = _path(reference[0], path)
                if resolved:
                    # Inline only this image's target; ordinary links may share the definition.
                    images.append(_Image(after, end, resolved, "(", reference[1] + ")"))
                consumed = end
    # An HTML tag in an image's alt text or title describes that image; it is not rendered.
    for start, end in src_spans:
        if literal[start]:
            continue
        if resolved := _path(source_text[start:end], path, markdown=False):
            images.append(_Image(start, end, resolved))
    images.sort(key=lambda image: image.start)
    return MarkdownArticle(_article_title(text, source_text, path), source_text, tuple(images))
