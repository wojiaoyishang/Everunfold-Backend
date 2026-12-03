"""Repository-relative Markdown paths. A whole ** segment matches zero or more directories."""

from fnmatch import fnmatchcase
from functools import cache


def validate_patterns(patterns: tuple[str, ...]) -> tuple[str, ...]:
    if not 1 <= len(patterns) <= 32 or not any(not p.startswith("!") for p in patterns):
        raise ValueError("请填写 1 到 32 条路径规则，至少包含一条匹配规则")
    for item in patterns:
        path = item.removeprefix("!")
        if (
            len(path) > 512
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or any(ord(c) < 32 or c in "\\[]#" for c in path)
            or any("**" in part and part != "**" for part in path.split("/"))
        ):
            raise ValueError("路径规则须相对于仓库，可用 *、? 和独立目录 **")
    return patterns


def _match(path: str, pattern: str) -> bool:
    parts = path.split("/")
    masks = pattern.split("/")

    @cache
    def match(p: int, m: int) -> bool:
        if m == len(masks):
            return p == len(parts)
        if masks[m] == "**":
            return match(p, m + 1) or (p < len(parts) and match(p + 1, m))
        return p < len(parts) and fnmatchcase(parts[p], masks[m]) and match(p + 1, m + 1)

    return match(0, 0)


def matches_markdown(path: str, patterns: tuple[str, ...]) -> bool:
    if not path.casefold().endswith((".md", ".markdown")):
        return False
    return any(_match(path, p) for p in patterns if not p.startswith("!")) and not any(
        _match(path, p[1:]) for p in patterns if p.startswith("!")
    )
