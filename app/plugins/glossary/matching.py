"""Bounded glossary rule evaluation over a filtered, article-scoped text projection."""

import re
from dataclasses import dataclass

from app.modules.maintenance.glossary_patterns import (  # isort: skip
    MAX_PATTERN_LENGTH as MAX_PATTERN_LENGTH,
    validate_regex as validate_regex,
)

MAX_RULE_MATCHES = 40
MAX_TOTAL_MATCHES = 200


@dataclass(frozen=True)
class MatchRule:
    kind: str
    pattern: str
    enabled: bool = True
    case_sensitive: bool = False
    whole_word: bool = True
    priority: int = 0


@dataclass(frozen=True)
class TextHit:
    text: str
    case_sensitive: bool
    whole_word: bool
    priority: int
    start: int


def evaluate_rules(source: str, rules: list[MatchRule]) -> list[TextHit]:
    """Return actual matched substrings, not regex source, within strict work budgets."""
    found: dict[tuple[str, bool, bool], TextHit] = {}
    for rule in rules:
        if not rule.enabled or not rule.pattern:
            continue
        if rule.kind == "regex":
            validate_regex(rule.pattern)
        expression = rule.pattern if rule.kind == "regex" else re.escape(rule.pattern)
        flags = 0 if rule.case_sensitive else re.IGNORECASE
        regex = re.compile(expression, flags)
        for index, match in enumerate(regex.finditer(source)):
            if index >= MAX_RULE_MATCHES or len(found) >= MAX_TOTAL_MATCHES:
                break
            start, end = match.span()
            if start == end:
                continue
            if rule.whole_word and (
                (start > 0 and _ascii_word(source[start - 1]) and _ascii_word(source[start]))
                or (end < len(source) and _ascii_word(source[end - 1]) and _ascii_word(source[end]))
            ):
                continue
            hit = TextHit(match.group(), rule.case_sensitive, rule.whole_word, rule.priority, start)
            key = (
                hit.text if hit.case_sensitive else hit.text.casefold(),
                hit.case_sensitive,
                hit.whole_word,
            )
            previous = found.get(key)
            if previous is None or hit.priority > previous.priority:
                found[key] = hit
    return sorted(found.values(), key=lambda hit: (-hit.priority, -len(hit.text), hit.text))


def _ascii_word(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")
