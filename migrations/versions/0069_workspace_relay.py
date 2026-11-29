"""Retire the workspace domain setting without touching node pairings."""

from alembic import op

revision = "0069_workspace_relay"
down_revision = "0068_media_mirror"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE site_settings SET data = data - '_admin_workspace_domain' "
        "WHERE data ? '_admin_workspace_domain'"
    )


def downgrade() -> None:
    # The old release uses its deployment default when the optional key is absent.
    pass
