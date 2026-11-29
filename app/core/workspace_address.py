"""Dedicated browser origins for delegated node workspaces."""

import hashlib
import re
from urllib.parse import urlsplit


def validate_template(value: str) -> str:
    value = value.strip().lower().rstrip("/")
    if not re.fullmatch(
        r"https?://\{node\}\.(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9-]+(?::[0-9]+)?", value
    ):
        raise ValueError("expected https://{node}.workspace.example.org")
    url = urlsplit(value.replace("{node}", "example"))
    if url.scheme == "http" and not (url.hostname or "").endswith(".localhost"):
        raise ValueError("workspace HTTP requires a .localhost domain")
    port = url.port
    if port == 0:
        raise ValueError("invalid workspace port")
    return (
        value.removesuffix(f":{port}")
        if (url.scheme, port) in {("http", 80), ("https", 443)}
        else value
    )


def workspace_origin(template: str, node: str, parent: str, user: str) -> str:
    # Two entry sites (or users) must not overwrite each other's host-only session.
    prefix = re.sub(r"[^a-z0-9-]", "-", node.lower())[:42].strip("-") or "node"
    identity = hashlib.sha256("\0".join((node, parent, user)).encode()).hexdigest()[:20]
    return template.replace("{node}", f"{prefix}-{identity}")


def workspace_host(template: str, authority: str) -> bool:
    suffix = template.split("{node}", 1)[1]
    return authority.lower().endswith(suffix)
