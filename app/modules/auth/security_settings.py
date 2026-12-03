"""Private access policy. SMTP credentials and CAPTCHA providers remain in their modules."""

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.runtime import Runtime
from app.modules.auth.accounts_schemas import (
    AccessSenderOption,
    AccessSettingsInput,
    AccessSettingsState,
    LoginGuardPolicy,
)
from app.modules.auth.registration_schemas import RegistrationMode
from app.modules.auth.service import AuthFailure
from app.modules.captcha.service import CONFIG_KEY, config_from_data
from app.modules.content.models import SiteSettings
from app.modules.settings.mail_service import (
    mail_profile,
    select_mail_profile,
    stored_mail_profiles,
)
from app.modules.settings.models import SettingsAudit
from app.modules.settings.service import SettingsService

ACCESS_KEY = "_access_private"


def login_guard_settings(private: dict[str, Any]) -> tuple[LoginGuardPolicy, int]:
    policy = private.get("login_guard") or {
        "enabled": False,
        "max_failures": 5,
        "window_minutes": 10,
        "ban_minutes": 15,
    }
    return LoginGuardPolicy.model_validate(policy), private.get("login_guard_epoch", 0)


def registration_mode(data: dict[str, Any]) -> RegistrationMode:
    value = data.get(ACCESS_KEY, {})
    mode = value.get("registration_mode") if isinstance(value, dict) else None
    if mode == "invite":
        return "invite"
    if mode == "open":
        return "open"
    return "closed"


def recovery_policy(data: dict[str, Any]) -> tuple[bool, int]:
    config = data.get(ACCESS_KEY, {})
    if not isinstance(config, dict):
        return False, 0
    epoch = config.get("password_recovery_epoch", 0)
    return config.get("password_recovery_enabled") is True, epoch if isinstance(epoch, int) else 0


def configured_sender(data: dict[str, Any]) -> str | None:
    config = data.get(ACCESS_KEY)
    if not isinstance(config, dict):
        return None
    sender = config.get("mail_profile_id")
    return sender if isinstance(sender, str) else None


def access_state(data: dict[str, Any]) -> AccessSettingsState:
    captcha = config_from_data(data)
    sender = configured_sender(data)
    _, profiles = stored_mail_profiles(data)
    selected = select_mail_profile(profiles, sender)
    return AccessSettingsState(
        revision=captcha.revision,
        login_captcha=captcha.rules.login,
        login_guard=login_guard_settings(data.get(ACCESS_KEY, {}))[0],
        registration_mode=registration_mode(data),
        password_recovery_enabled=recovery_policy(data)[0],
        registration_captcha=captcha.rules.registration,
        email_verification_captcha=captcha.rules.email_verification,
        mail_profile_id=UUID(sender) if sender else None,
        mail_ready=bool(selected and selected.ready),
        mail_profiles=[
            AccessSenderOption(id=item.id, name=item.name) for item in profiles if item.ready
        ],
    )


async def read_access_settings(session: AsyncSession) -> AccessSettingsState:
    site = await session.scalar(select(SiteSettings).where(SiteSettings.id == 1))
    return access_state(site.data if site else {})


async def save_access_settings(
    session: AsyncSession, runtime: Runtime, actor_id: UUID, payload: AccessSettingsInput
) -> AccessSettingsState:
    site = await SettingsService(session, runtime.settings).site(locked=True)
    captcha = config_from_data(site.data)
    if payload.expected_revision != captcha.revision:
        raise AuthFailure(409, 40986, "验证码或认证设置已更新，请重新读取后保存")
    sender = payload.mail_profile_id
    updates_sender = "mail_profile_id" in payload.model_fields_set
    if updates_sender and sender is not None:
        selected = mail_profile(site.data, sender)
        if not selected or not selected.ready:
            raise AuthFailure(422, 42272, "请选择已启用且配置完整的发信配置")
    recovery_enabled, recovery_epoch = recovery_policy(site.data)
    if (
        payload.password_recovery_enabled is not None
        and payload.password_recovery_enabled != recovery_enabled
    ):
        recovery_enabled = payload.password_recovery_enabled
        recovery_epoch += 1
    captcha.revision += 1
    if payload.login_captcha is not None:
        captcha.rules.login = payload.login_captcha
    if payload.registration_captcha is not None:
        captcha.rules.registration = payload.registration_captcha
    if payload.email_verification_captcha is not None:
        captcha.rules.email_verification = payload.email_verification_captcha
    previous_guard, guard_epoch = login_guard_settings(site.data.get(ACCESS_KEY, {}))
    guard = payload.login_guard or previous_guard
    site.data = {
        **site.data,
        CONFIG_KEY: captcha.model_dump(mode="json"),
        ACCESS_KEY: {
            **site.data.get(ACCESS_KEY, {}),
            "login_guard": guard.model_dump(),
            "login_guard_epoch": guard_epoch + int(guard.enabled != previous_guard.enabled),
            "mail_profile_id": (
                (str(sender) if sender else None)
                if updates_sender
                else configured_sender(site.data)
            ),
            "registration_mode": payload.registration_mode or registration_mode(site.data),
            "password_recovery_enabled": recovery_enabled,
            "password_recovery_epoch": recovery_epoch,
        },
    }
    session.add(
        SettingsAudit(
            user_id=actor_id,
            resource="access",
            revision=captcha.revision,
            changes=payload.model_dump(
                mode="json", exclude={"expected_revision"}, exclude_unset=True
            ),
        )
    )
    await session.commit()
    return access_state(site.data)
