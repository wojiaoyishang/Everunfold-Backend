"""Worker-only delivery for short-lived account email verification codes."""

from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.database import Database
from app.core.jobs.progress import task_progress
from app.core.plugins.business_events import subscribers
from app.modules.auth.email_verification_models import EmailVerification
from app.modules.auth.email_verification_service import is_verified_address
from app.modules.auth.mail_codes import open_code
from app.modules.auth.models import User
from app.modules.auth.security_delivery import (
    observe_security_mail,
    send_security_mail,
    verification_message,
)
from app.modules.content.models import SiteSettings
from app.modules.notifications.catalog import EMAIL_VERIFICATION
from app.modules.settings.mail_service import delivery_profile


async def deliver(config: Settings) -> dict[str, Any]:
    database = Database(config.database.url.get_secret_value())
    try:
        now = datetime.now(UTC)
        async with database.session_factory() as session:
            await session.execute(
                delete(EmailVerification).where(
                    EmailVerification.created_at < now - timedelta(days=7)
                )
            )
            await session.execute(
                update(EmailVerification)
                .where(
                    EmailVerification.status.in_(["queued", "sending"]),
                    EmailVerification.expires_at <= now,
                )
                .values(status="expired", error="expired", delivery_code="")
            )
            await session.execute(
                update(EmailVerification)
                .where(
                    EmailVerification.status == "sending",
                    EmailVerification.lease_until < now,
                )
                .values(status="failed", error="interrupted", delivery_code="")
            )
            row = await session.scalar(
                select(EmailVerification)
                .where(
                    EmailVerification.status == "queued",
                    EmailVerification.expires_at > now,
                )
                .order_by(EmailVerification.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                await session.commit()
                return {"processed": 0}
            site = await session.get(SiteSettings, 1)
            data = site.data if site else {}
            handlers = subscribers(data)
            profile = delivery_profile(data, row.mail_profile_id, row.mail_revision)
            code = open_code(config.auth, EMAIL_VERIFICATION, row.id, row.delivery_code)
            if profile is None or not code:
                row.status = "failed"
                row.error = "email_not_configured" if profile is None else "request_unavailable"
                row.delivery_code = ""
                await session.commit()
                observe_security_mail(
                    handlers,
                    "failed",
                    row.id,
                    kind=EMAIL_VERIFICATION,
                    reason=row.error,
                    recipient=row.email,
                    mail_profile_id=row.mail_profile_id,
                )
                return {"processed": 1}
            user = await session.get(User, row.user_id)
            if user is None or not user.active or user.revision != row.profile_revision:
                row.status, row.error, row.delivery_code = (
                    "failed",
                    "recipient_unavailable",
                    "",
                )
                await session.commit()
                observe_security_mail(
                    handlers,
                    "suppressed",
                    row.id,
                    kind=EMAIL_VERIFICATION,
                    reason="recipient_unavailable",
                    recipient=row.email,
                    mail_profile_id=row.mail_profile_id,
                )
                return {"processed": 1}
            if is_verified_address(user, row.email):
                row.status, row.error, row.delivery_code = "expired", "already_verified", ""
                await session.commit()
                observe_security_mail(
                    handlers,
                    "suppressed",
                    row.id,
                    kind=EMAIL_VERIFICATION,
                    reason="already_verified",
                    recipient=row.email,
                    mail_profile_id=row.mail_profile_id,
                )
                return {"processed": 1}
            lease_until = now + timedelta(seconds=150)
            row.status = "sending"
            row.lease_until = lease_until
            identity = row.id
            recipient = row.email
            message = await verification_message(
                session,
                config,
                user.preferred_locale,
                code,
                max(1, ceil((row.expires_at - now).total_seconds() / 60)),
                display_name=user.display_name,
            )
            row.delivery_code = ""
            await session.commit()

        await task_progress(stage="email-verification", message="Sending verification email")
        status, error, duration_ms = await send_security_mail(profile, recipient, identity, message)
        async with database.session_factory() as session:
            updated = await session.scalar(
                update(EmailVerification)
                .where(
                    EmailVerification.id == identity,
                    EmailVerification.status == "sending",
                )
                .values(
                    status="sent" if status == "sent" else "failed",
                    error="delivery_unknown" if status == "unknown" else error,
                    delivery_code="",
                    sent_at=datetime.now(UTC) if status == "sent" else None,
                    lease_until=None,
                )
                .returning(EmailVerification.id)
            )
            await session.commit()
        if updated is not None:
            observe_security_mail(
                handlers,
                status,
                identity,
                kind=EMAIL_VERIFICATION,
                reason=error,
                recipient=recipient,
                mail_profile_id=profile.id,
                duration_ms=duration_ms,
            )
        return {"processed": 1}
    finally:
        await database.close()
