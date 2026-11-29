"""Dedicated browser origins for delegated node workspaces."""

import hashlib
import re
from urllib.parse import urlsplit

ISSUED_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,41}-[a-f0-9]{20}")


def issued_workspace_host(authority: str) -> bool:
    label, dot, _ = authority.partition(".")
    return bool(dot and ISSUED_LABEL.fullmatch(label))


def validate_template(value: str) -> str:
    value = value.strip().lower().rstrip("/")
    if not re.fullmatch(
        r"https?://\{node\}\.(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9-]+(?::[0-9]+)?", value
    ):
        raise ValueError("expected https://{node}.workspace.example.org")
    url = urlsplit(value.replace("{node}", "example"))
    suffix = (url.hostname or "").removeprefix("example.")
    if len(suffix) > 189 or any(
        len(label) > 63 or label.startswith("-") or label.endswith("-")
        for label in suffix.split(".")
    ):
        raise ValueError("invalid workspace DNS name")
    if url.scheme == "http" and not (url.hostname or "").endswith(".localhost"):
        raise ValueError("workspace HTTP requires a .localhost domain")
    port = url.port
    if port == 0:
        raise ValueError("invalid workspace port")
    origin = f"{url.scheme}://{{node}}.{suffix}"
    return (
        origin
        if port is None or (url.scheme, port) in {("http", 80), ("https", 443)}
        else f"{origin}:{port}"
    )


def workspace_origin(template: str, node: str, parent: str, user: str) -> str:
    # Two entry sites (or users) must not overwrite each other's host-only session.
    prefix = re.sub(r"[^a-z0-9-]", "-", node.lower())[:42].strip("-") or "node"
    identity = hashlib.sha256("\0".join((node, parent, user)).encode()).hexdigest()[:20]
    return template.replace("{node}", f"{prefix}-{identity}")


def workspace_host(template: str, authority: str) -> bool:
    suffix = template.split("{node}", 1)[1]
    _, dot, domain = authority.lower().partition(".")
    return bool(dot and domain == suffix[1:])
