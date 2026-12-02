"""Site media limits apply at validation time, independently of names and picker defaults."""

import base64
import io

import pytest
from PIL import Image
from pydantic import ValidationError

from app.modules.auth.business_auth import route_permission
from app.modules.auth.service import AuthFailure
from app.modules.media.upload_schemas import DEFAULT_UPLOAD_LIMITS, MIB, MediaUploadLimits
from app.modules.media.upload_validation import validate_upload
from app.modules.media.validation import validate_icon
from app.modules.settings.defaults import public_settings, stored_settings


def test_legacy_site_and_restoring_defaults_leave_no_upload_override() -> None:
    original = {"name": "Site", "author": "Author", "unrelated": "keep"}
    profile = public_settings(original)
    assert profile.site.upload_limits == DEFAULT_UPLOAD_LIMITS
    assert "upload_limits" not in profile.site.model_dump()
    limits = MediaUploadLimits(image_mb=32, video_mb=64, file_mb=96)
    profile.site.upload_limits = limits
    saved = stored_settings(original, profile)
    assert public_settings(saved).site.upload_limits == limits
    profile.site.upload_limits = MediaUploadLimits()
    restored = stored_settings(saved, profile)
    assert "upload_limits" not in restored and restored["unrelated"] == "keep"
    assert route_permission("/v1/admin/media/upload-limits", "GET", {}) == ("media:upload", True)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("file_mb", 0),
        ("image_mb", 129),
        ("video_mb", True),
        ("font_mb", 1.5),
        ("icon_mb", 5),
        ("svg_mb", -1),
    ],
)
def test_limit_validation(key: str, value: object) -> None:
    with pytest.raises(ValidationError):
        MediaUploadLimits.model_validate({key: value})


def test_limits_follow_validated_type_and_allow_lowering_or_raising() -> None:
    stream = io.BytesIO()
    Image.new("RGB", (768, 768), "tan").save(stream, "PNG", compress_level=0)
    png = stream.getvalue()
    assert len(png) > MIB
    small = MediaUploadLimits(image_mb=1, file_mb=2, svg_mb=2, icon_mb=2)
    assert validate_upload(b"a" * (MIB + 1), "file.bin", "library", small)[:2] == (
        "application/octet-stream",
        "bin",
    )
    with pytest.raises(AuthFailure) as image:
        validate_upload(png, "renamed.bin", "library", small)
    assert image.value.status == 413
    assert validate_upload(png, "sample.png", "library", MediaUploadLimits(image_mb=2, file_mb=1))[
        :2
    ] == ("image/png", "png")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><desc>' + b"a" * MIB + b"</desc></svg>"
    for filename, purpose in (("picture.svg", "library"), ("logo.svg", "icon")):
        with pytest.raises(AuthFailure) as rejected:
            validate_upload(svg, filename, purpose)
        assert rejected.value.status == 413
        assert validate_upload(svg, filename, purpose, small)[:2] == ("image/svg+xml", "svg")
    assert validate_icon(base64.b64encode(svg).decode(), small)[1:] == ("image/svg+xml", "svg")
    for filename, data, purpose in (
        ("data.bin", b"x" * (MIB + 1), "library"),
        ("clip.webm", b"\x1aE\xdf\xa3" + b"x" * MIB, "library"),
        ("face.otf.woff2", b"wOF2" + b"x" * MIB, "library"),
    ):
        with pytest.raises(AuthFailure) as rejected:
            validate_upload(
                data, filename, purpose, MediaUploadLimits(file_mb=1, video_mb=1, font_mb=1)
            )
        assert rejected.value.status == 413
