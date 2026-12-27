"""Glossary prose projection shared by imports, matching and relation lookup."""

import html
import re
import unicodedata
from urllib.parse import unquote, urlsplit

from app.modules.shortcodes.prose import without_glossary_popups
from app.modules.shortcodes.regions import without_region_markers

CODE_FENCE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
HTML_NON_PROSE = re.compile(r"<(code|pre|script|style|template)\b[^>]*>.*?</\1\s*>", re.I | re.S)
INLINE_CODE = re.compile(r"`[^`\n]+`")


HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
HTML_LINK = re.compile(r"<a\b[^>]*>[\s\S]*?</a>", re.IGNORECASE)


MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\([^)]*\)")
HTML_TAG = re.compile(r"<[^>]+>")
HREF = re.compile(r"""\shref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
TERM_PATH = re.compile(r"/(?:[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]+)*/)?glossary/([^/]+)/?")


def visible_markup(blocks: list[dict[str, object]]) -> list[str]:
    pieces = []
    for block in blocks:
        source = without_region_markers(str(block.get("content", "")))
        source = CODE_FENCE.sub(" ", source)
        source = INLINE_CODE.sub(" ", source)
        source = HTML_COMMENT.sub(" ", source)
        source = HTML_NON_PROSE.sub(" ", source)
        pieces.append(without_glossary_popups(source))
    return pieces


def term_links(blocks: list[dict[str, object]]) -> list[str]:
    """Keep the link host so a third-party glossary cannot count as a backlink."""
    links: set[str] = set()
    for source in visible_markup(blocks):
        urls = [
            next(part for part in attr.groups() if part is not None)
            for link in HTML_LINK.finditer(source)
            if (attr := HREF.search(link[0].split(">", 1)[0]))
        ]
        for link in MARKDOWN_LINK.finditer(source):
            if not link[0].startswith("!"):
                dest = link[0].split("](", 1)[1][:-1].strip()
                if dest:
                    urls.append(dest.split()[0].strip("<>"))
        for url in urls:
            try:
                parsed = urlsplit(html.unescape(url))
            except ValueError:
                continue
            if parsed.scheme not in ("", "http", "https"):
                continue
            if match := TERM_PATH.fullmatch(parsed.path):
                slug = unicodedata.normalize("NFKC", unquote(match[1])).casefold()
                if len(slug) <= 120 and "\x00" not in slug:
                    links.add(f"{parsed.netloc.lower()}/{slug}")
    return sorted(links)


def searchable_source(blocks: list[dict[str, object]]) -> str:
    """Only visible prose participates; code, markup and authored links are excluded."""
    pieces: list[str] = []
    for source in visible_markup(blocks):
        source = HTML_LINK.sub(" ", source)
        source = MARKDOWN_LINK.sub(" ", source)
        source = HTML_TAG.sub(" ", source)
        pieces.append(html.unescape(source))
    return unicodedata.normalize("NFKC", "\n".join(pieces))


def term_source(body: list[dict[str, object]], summary: str) -> str:
    if any(str(block.get("content", "")).strip() for block in body):
        return searchable_source(body)
    return searchable_source([{"content": summary}])


# Index character pairs to find Chinese as well as Latin literals without requiring
# a PostgreSQL extension. Keys longer than two characters are reserved for fallback.
# Every candidate still goes through the actual rule engine (case, boundaries, etc.).
REGEX_KEY = ":regex"
OVERFLOW_KEY = ":long"
MAX_KEYS = 4096


def _fold(text: str) -> str:
    # Python's IGNORECASE includes the two extra I variants.
    return text.replace("İ", "i").replace("ı", "i").casefold()


def prose_keys(source: str) -> list[str]:
    if not source.strip():
        return []
    text = _fold(source)
    keys = {REGEX_KEY}
    for i, char in enumerate(text):
        keys.add(char)
        keys.add(text[i : i + 2])
        if len(keys) > MAX_KEYS:
            return [REGEX_KEY, OVERFLOW_KEY]
    return sorted(keys)


def pattern_keys(
    title: str,
    aliases: list[str],
    auto_match_title: bool,
    match_rules: list[dict[str, object]] | None,
) -> list[str]:
    keys = {_fold(alias)[:2] for alias in aliases}
    if auto_match_title and title:
        keys.add(_fold(title)[:2])
    for rule in match_rules or []:
        if rule.get("enabled", True):
            keys.add(REGEX_KEY if rule.get("kind") == "regex" else _fold(str(rule["pattern"]))[:2])
    # Long texts use a conservative fallback to avoid unbounded index growth.
    return sorted(keys | {OVERFLOW_KEY}) if keys else []
