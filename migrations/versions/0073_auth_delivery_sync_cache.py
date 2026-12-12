"""Protect pending verification mail and index the inputs to synchronized Markdown drafts."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

from app.core.config import load_settings
from app.modules.auth.mail_codes import code_digest, open_code, seal_code

revision = "0073_auth_delivery_sync_cache"
down_revision = "0072_git_blog_sync"
branch_labels = None
depends_on = None

TABLES = {
    "email_verifications": "security.email_verification",
    "pending_registrations": "security.registration_verification",
    "password_recoveries": "security.password_recovery",
}


def migrate_mail(upgrade: bool) -> None:
    connection = op.get_bind()
    auth = (context.config.attributes.get("settings") or load_settings()).auth
    for name, purpose in TABLES.items():
        short = name != "password_recoveries"
        table = sa.table(
            name,
            sa.column("id", sa.Uuid()),
            sa.column("delivery_code", sa.Text()),
            sa.column("status", sa.String()),
            sa.column("expires_at", sa.DateTime(timezone=True)),
            sa.column("code_hash", sa.String()),
            *([sa.column("salt", sa.String())] if short else []),
        )
        # A worker has already built the message before changing the status to sending.
        pending = sa.and_(table.c.status == "queued", table.c.expires_at > sa.func.now())
        connection.execute(
            table.update().where(~pending, table.c.delivery_code != "").values(delivery_code="")
        )
        if not upgrade and short:
            # A delivered HMAC-protected code cannot be converted back without its plaintext.
            outstanding = (
                sa.select(table.c.id)
                .where(
                    table.c.salt.startswith("v1:"),
                    table.c.delivery_code == "",
                    table.c.status.in_(("sending", "sent", "unknown")),
                    table.c.expires_at > sa.func.now(),
                )
                .limit(1)
            )
            if connection.scalar(outstanding):
                raise RuntimeError("请在仍有效的邮箱验证码到期或已使用后再降级。")
        for row in connection.execute(sa.select(table).where(pending, table.c.delivery_code != "")):
            salt = row.salt if short else ""
            if upgrade:
                code = row.delivery_code
                saved = seal_code(auth, purpose, row.id, code)
                salt = "v1:" + salt if short else ""
            else:
                code = open_code(auth, purpose, row.id, row.delivery_code)
                if not code:
                    raise RuntimeError("待投递的验证码无法解密，请核对应用主密钥。")
                saved = code
                salt = salt.removeprefix("v1:")
            values = {"delivery_code": saved}
            if short:
                values.update(salt=salt, code_hash=code_digest(auth, purpose, row.id, salt, code))
            connection.execute(table.update().where(table.c.id == row.id).values(**values))


def upgrade() -> None:
    op.alter_column("password_recoveries", "delivery_code", type_=sa.Text())
    op.add_column("git_blog_sync_bindings", sa.Column("image_paths", postgresql.JSONB()))
    migrate_mail(True)


def downgrade() -> None:
    migrate_mail(False)
    op.drop_column("git_blog_sync_bindings", "image_paths")
    op.alter_column("password_recoveries", "delivery_code", type_=sa.String(32))
