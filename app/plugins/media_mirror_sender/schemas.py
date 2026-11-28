"""Identifiers and administrator task parameters shared with plugin registration."""

from pydantic import Field

from app.core.schemas import PublicModel
from app.modules.settings.media_mirror_schemas import MIRROR_SENDER

PLUGIN_ID = MIRROR_SENDER


class RetryParameters(PublicModel):
    node_id: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{0,63})?$", title="节点 ID（留空为全部）"
    )
    resend_delivered: bool = Field(default=False, title="重发已同步文件")
