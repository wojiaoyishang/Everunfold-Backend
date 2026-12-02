"""Enforce the configured encoded-file budget before format-specific processing."""

from app.core.i18n import i18n
from app.modules.auth.service import AuthFailure
from app.modules.media.upload_schemas import MIB


def require_upload_size(byte_count: int, max_mb: int, *, code: int = 41330) -> None:
    if byte_count > max_mb * MIB:
        raise AuthFailure(413, code, i18n.t("media.upload_size_limit", limit=max_mb))
