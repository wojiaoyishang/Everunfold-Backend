"""Register all ORM tables for developer-invoked Alembic schema comparisons."""

from app.core.jobs import models as runtime_models  # noqa: F401
from app.core.jobs import progress_models as progress_models  # noqa: F401
from app.modules.auth import avatar_models as avatar_models  # noqa: F401
from app.modules.auth import credentials_models as credentials_models  # noqa: F401
from app.modules.auth import email_verification_models as email_verification_models  # noqa: F401
from app.modules.auth import models as auth_models  # noqa: F401 - include module metadata
from app.modules.auth import preset_models as preset_models  # noqa: F401
from app.modules.auth import recovery_models as recovery_models  # noqa: F401
from app.modules.auth import registration_models as registration_models  # noqa: F401
from app.modules.captcha import comments as comments  # noqa: F401
from app.modules.comments import workspace_models as workspace_models  # noqa: F401
from app.modules.content import (
    draft_models,  # noqa: F401
    models,  # noqa: F401 - include module metadata
    publication_models,  # noqa: F401
)
from app.modules.content.collaboration import models as collaboration_models  # noqa: F401
from app.modules.media import models as media_models  # noqa: F401
from app.modules.notifications import models as notification_models  # noqa: F401
from app.modules.pages import models as page_models  # noqa: F401
from app.modules.settings import models as settings_models  # noqa: F401
from app.modules.shortcodes import models as shortcode_models  # noqa: F401
from app.modules.shortcodes import regions as shortcode_regions  # noqa: F401
from app.plugins.ai_writing import models as ai_writing_models  # noqa: F401
from app.plugins.git_blog_sync import bindings as git_blog_sync_bindings  # noqa: F401
from app.plugins.git_blog_sync import models as git_blog_sync_models  # noqa: F401
from app.plugins.glossary import models as glossary_models  # noqa: F401
from app.plugins.media_mirror_sender import models as media_mirror_models  # noqa: F401
