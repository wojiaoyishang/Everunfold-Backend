"""Worker delivery of registration email verification codes."""

from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.database import Database
from app.core.jobs.progress import task_progress
from app.core.plugins.business_events import subscribers
from app.modules.auth.mail_codes import open_code
from app.modules.auth.registration_models import PendingRegistration, RegistrationInvite
from app.modules.auth.registration_service import available
from app.modules.auth.security_delivery import (
    observe_security_mail,
    send_security_mail,
    verification_message,
)
from app.modules.auth.security_settings import registration_mode
from app.modules.content.models import SiteSettings
from app.modules.notifications.catalog import REGISTRATION_VERIFICATION
from app.modules.settings.mail_service import delivery_profile


async def deliver(config: Settings) -> dict[str, Any]:
    database = Database(config.database.url.get_secret_value())
    try:
        now = datetime.now(UTC)
        async with database.session_factory() as session:
            await session.execute(
                delete(PendingRegistration).where(PendingRegistration.expires_at <= now)
            )
            await session.execute(
                update(PendingRegistration)
                .where(
                    PendingRegistration.status == "sending", PendingRegistration.lease_until <= now
                )
                .values(status="unknown", delivery_code="", lease_until=None)
            )
            row = await session.scalar(
                select(PendingRegistration)
                .where(PendingRegistration.status == "queued", PendingRegistration.expires_at > now)
                .order_by(PendingRegistration.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if not row:
                await session.commit()
                return {"processed": 0}
            site = await session.get(SiteSettings, 1)
            data = site.data if site else {}
            handlers = subscribers(data)
            mail = delivery_profile(data, row.mail_profile_id, row.mail_revision)
            invite = await session.get(RegistrationInvite, row.invite_id) if row.invite_id else None
            code = open_code(config.auth, REGISTRATION_VERIFICATION, row.id, row.delivery_code)
            mode = registration_mode(data)
            if (
                mail is None
                or mode == "closed"
                or ((mode == "invite" or row.invite_id is not None) and not available(invite, now))
                or not code
            ):
                row.status, row.delivery_code = "failed", ""
                await session.commit()
                observe_security_mail(
                    handlers,
                    "suppressed" if mail is not None else "failed",
                    row.id,
                    kind=REGISTRATION_VERIFICATION,
                    recipient=row.email,
                    mail_profile_id=row.mail_profile_id,
                    reason="request_unavailable" if mail is not None else "email_not_configured",
                )
                return {"processed": 1}
            row.status = "sending"
            row.lease_until = now + timedelta(seconds=150)
            identity, recipient = row.id, row.email
            minutes = max(1, ceil((row.expires_at - now).total_seconds() / 60))
            message = await verification_message(
                session,
                config,
                row.locale,
                code,
                minutes,
                display_name=row.display_name,
                event=REGISTRATION_VERIFICATION,
            )
            row.delivery_code = ""
            await session.commit()

        await task_progress(stage="registration", message="Sending registration verification email")
        status, error, duration_ms = await send_security_mail(mail, recipient, identity, message)
        async with database.session_factory() as session:
            updated = await session.scalar(
                update(PendingRegistration)
                .where(PendingRegistration.id == identity, PendingRegistration.status == "sending")
                .values(
                    status=status,
                    lease_until=None,
                    sent_at=datetime.now(UTC) if status == "sent" else None,
                )
                .returning(PendingRegistration.id)
            )
            await session.commit()
        if updated is not None:
            observe_security_mail(
                handlers,
                status,
                identity,
                kind=REGISTRATION_VERIFICATION,
                reason=error,
                recipient=recipient,
                mail_profile_id=mail.id,
                duration_ms=duration_ms,
            )
        return {"processed": 1}
    finally:
        await database.close()
