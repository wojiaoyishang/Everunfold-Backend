"""Resolve a batch of notification events and enqueue deliveries in one transaction."""

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugins.business_events import BusinessEvent, dispatch, subscribers
from app.modules.auth.models import User
from app.modules.auth.permissions import user_permissions
from app.modules.comments.reply_notifications import current_reply_link
from app.modules.content.models import SiteSettings
from app.modules.notifications.catalog import (
    COMMENT_REPLY_PUBLISHED,
    default_template,
)
from app.modules.notifications.email_context import (
    comment_data,
    email_urls,
    mail_reason,
    site_variables,
    stored_brand,
)
from app.modules.notifications.events import (
    event_registry,
    recipient_event_data,
    subject_address_current,
)
from app.modules.notifications.models import (
    NotificationDelivery,
    NotificationEvent,
    NotificationInbox,
    NotificationRoute,
    NotificationTemplate,
)
from app.modules.notifications.observability import delivery_event
from app.modules.notifications.render import (
    header_value,
    render_html_template,
    render_template,
    sanitize_email_html,
)
from app.modules.notifications.routing import EMAIL, IN_APP
from app.modules.settings.mail_service import (
    select_mail_profile,
    stored_mail_profiles,
)


class NotificationDispatcher:
    def __init__(self, session: AsyncSession, config: Settings) -> None:
        self.session = session
        self.config = config

    async def template_for(
        self, event_type: str, platform_id: str, locale: str, *, event_title: str = ""
    ) -> tuple[NotificationTemplate | None, str, str, str, bool, str]:
        locales = [locale, locale.split("-", 1)[0], "zh-CN", "en"]
        templates = await self.session.scalars(
            select(NotificationTemplate).where(
                NotificationTemplate.event_type == event_type,
                NotificationTemplate.platform_id == platform_id,
                NotificationTemplate.locale.in_(locales),
                NotificationTemplate.enabled.is_(True),
            )
        )
        by_locale = {item.locale: item for item in templates}
        for candidate in locales:
            row = by_locale.get(candidate)
            if row:
                fallback = default_template(
                    event_type, platform_id, candidate, event_title=event_title
                )
                return (
                    row,
                    row.subject or fallback.subject,
                    row.text or fallback.text,
                    row.html,
                    row.html_enabled,
                    fallback.href,
                )
        fallback = default_template(event_type, platform_id, locale, event_title=event_title)
        return (
            None,
            fallback.subject,
            fallback.text,
            fallback.html,
            bool(fallback.html),
            fallback.href,
        )

    async def _recipients(self, route: NotificationRoute, event: NotificationEvent) -> list[User]:
        if route.recipient_type in {"subject", "user"}:
            if route.recipient_type == "subject":
                identity = event.subject_id
            else:
                try:
                    identity = UUID(route.recipient_value)
                except ValueError:
                    return []
            user = await self.session.get(User, identity) if identity else None
            return [user] if user and user.active else []
        active = select(User).where(User.active.is_(True))
        if route.recipient_type == "role":
            return list(
                (await self.session.scalars(active.where(User.role == route.recipient_value))).all()
            )
        if route.recipient_type == "permission":
            return [
                user
                for user in (await self.session.scalars(active)).all()
                if route.recipient_value in user_permissions(user)
            ]
        return []

    async def dispatch_events(self) -> int:
        events = (
            await self.session.scalars(
                select(NotificationEvent)
                .where(NotificationEvent.dispatched_at.is_(None))
                .order_by(NotificationEvent.occurred_at)
                .limit(20)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not events:
            await self.session.commit()
            return 0
        routes = (
            await self.session.scalars(
                select(NotificationRoute).where(
                    NotificationRoute.enabled.is_(True),
                    NotificationRoute.event_type.in_({event.event_type for event in events}),
                )
            )
        ).all()
        created = 0
        now = datetime.now(UTC)
        site = await self.session.get(SiteSettings, 1)
        mail_data = site.data if site else {}
        registry = event_registry(mail_data)
        handlers = subscribers(mail_data)
        business_events: list[BusinessEvent] = []
        mail_revision, mail_profiles = stored_mail_profiles(mail_data)
        brand_variables = None
        for event in events:
            entry = registry.get(event.event_type)
            if (
                entry is None
                or entry.build != event.source_build
                or entry.definition.delivery_mode != "notification"
            ):
                event.dispatched_at = now
                continue
            definition = entry.definition
            reply_url = None
            if event.event_type == COMMENT_REPLY_PUBLISHED:
                reply_url = await current_reply_link(
                    self.session, event.resource_id, event.subject_id
                )
                if not reply_url:
                    event.dispatched_at = now
                    continue
            event_variables = {
                "id": str(event.id),
                "title": definition.title,
                "occurred_at": event.occurred_at.isoformat(),
            }
            event_routes = [route for route in routes if route.event_type == event.event_type]
            targets: dict[tuple[str, UUID], tuple[NotificationRoute, User]] = {}
            for route in event_routes:
                if not definition.accepts_recipient(
                    route.recipient_type, route.recipient_value
                ) or not definition.accepts_platform(route.platform_id):
                    continue
                for user in await self._recipients(route, event):
                    targets.setdefault((route.platform_id, user.id), (route, user))
            for (platform_id, _), (route, target_user) in sorted(targets.items()):
                if (
                    platform_id == EMAIL
                    and definition.recipient_mode == "subject"
                    and (
                        not subject_address_current(event, target_user)
                        or (reply_url is not None and not target_user.comment_reply_email)
                    )
                ):
                    continue
                event_data = (
                    comment_data(event.data, event.resource_id)
                    if event.event_type == "comment.pending_review"
                    else recipient_event_data(event, target_user)
                )
                if reply_url:
                    event_data = {"resource": {"url": reply_url}}
                variables = {**event_data, "event": event_variables}
                template, subject, text, html_text, html_enabled, href = await self.template_for(
                    event.event_type,
                    platform_id,
                    target_user.preferred_locale,
                    event_title=definition.title,
                )
                href = render_template(href, variables)
                values = variables
                if platform_id == EMAIL:
                    if brand_variables is None:
                        brand_variables = await site_variables(
                            self.session, self.config, mail_data, stored_brand(mail_data)
                        )
                    values = {
                        **email_urls(variables, brand_variables["url"]),
                        "site": brand_variables,
                        "recipient": {"display_name": target_user.display_name},
                        "mail": {
                            "reason": mail_reason(
                                event.event_type,
                                template.locale if template else target_user.preferred_locale,
                            )
                        },
                    }
                subject = header_value(render_template(subject, values))
                text = render_template(text, values)
                rendered_html = (
                    sanitize_email_html(render_html_template(html_text, values))
                    if platform_id == EMAIL and html_enabled and html_text.strip()
                    else ""
                )
                selected_mail_profile = (
                    select_mail_profile(mail_profiles, route.mail_profile_id)
                    if platform_id == EMAIL
                    else None
                )
                delivery = NotificationDelivery(
                    id=uuid5(
                        NAMESPACE_URL,
                        f"everunfold:notification-delivery:{event.id}:{target_user.id}:{platform_id}",
                    ),
                    event_id=event.id,
                    user_id=target_user.id,
                    platform_id=platform_id,
                    mail_profile_id=(
                        str(selected_mail_profile.id)
                        if selected_mail_profile
                        else route.mail_profile_id
                    ),
                    mail_config_revision=(mail_revision if platform_id == EMAIL else None),
                    template_id=template.id if template else None,
                    locale=target_user.preferred_locale,
                    subject=subject,
                    text=text,
                    html=rendered_html,
                    href=href,
                    destination=target_user.email if platform_id == EMAIL else "",
                    status="pending",
                    attempts=0,
                    next_attempt_at=now,
                    created_at=now,
                )
                self.session.add(delivery)
                if platform_id == IN_APP:
                    await self.session.execute(
                        insert(NotificationInbox)
                        .values(
                            id=uuid5(
                                NAMESPACE_URL,
                                f"everunfold:notification-inbox:{event.id}:{target_user.id}",
                            ),
                            event_id=event.id,
                            user_id=target_user.id,
                            title=subject,
                            text=text,
                            href=href,
                            created_at=now,
                        )
                        .on_conflict_do_nothing(),
                    )
                    delivery.status, delivery.finished_at = "sent", now
                    if handlers:
                        business_events.append(
                            delivery_event("sent", IN_APP, delivery.id, kind=event.event_type)
                        )
                created += 1
            event.dispatched_at = now
        await self.session.commit()
        for business_event in business_events:
            dispatch(handlers, business_event)
        return created
