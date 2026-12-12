"""One-time account email verification with a local SMTP server and isolated database."""

import asyncio
import os
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email import policy as email_policy
from pathlib import Path
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
from anyio import CapacityLimiter
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.engine import make_url

from app.core.config import Settings, load_settings
from app.core.database import Database
from app.entrypoints.api import create_app
from app.modules.auth.accounts_schemas import (
    AccountProfile,
    EmailVerificationConfirm,
    EmailVerificationRequest,
    ProfileFields,
    ProfileSave,
)
from app.modules.auth.accounts_service import AccountsService
from app.modules.auth.bootstrap import seed_admin
from app.modules.auth.email_verification_delivery import deliver
from app.modules.auth.email_verification_models import EmailVerification
from app.modules.auth.email_verification_service import EmailVerificationService
from app.modules.auth.mail_codes import open_code
from app.modules.auth.models import AuthAuditEvent, User
from app.modules.auth.recovery_delivery import deliver as deliver_recovery
from app.modules.auth.registration_delivery import deliver as deliver_registration
from app.modules.auth.service import AuthFailure, AuthService
from app.modules.notifications.catalog import (
    EMAIL_VERIFICATION,
    EMAIL_VERIFIED,
    REGISTRATION_SUCCEEDED,
    USER_CREATED,
)
from app.modules.notifications.delivery import deliver_notifications
from app.modules.notifications.models import NotificationEvent, NotificationInbox
from app.modules.settings.mail_schemas import MailSenderProfileInput, SaveMailSettings
from app.modules.settings.mail_service import MailSettingsService
from app.modules.settings.service import SettingsService
from tests.test_accounts import ORIGIN, PASSWORD, headers, signed_in
from tests.test_mail_delivery import preferences, smtp_server
from tests.test_settings_processes import toml_text

ROOT = Path(__file__).resolve().parents[1]


async def verify_invitation_registration(
    admin: TestClient, settings: Settings, messages: list[bytes]
) -> str:
    registration = "/v1/auth/registration"
    save_security_template(admin, "security.registration_verification", "注册自定义模板")

    invitations = "/v1/admin/access/invitations"
    access_path = "/v1/admin/access/settings"
    captcha_path = "/v1/admin/captcha"
    access = admin.get(access_path).json()["data"]
    assert admin.get(registration + "/options").json()["data"]["mode"] == "closed"
    policy = {
        "expected_revision": access["revision"],
        "registration_mode": "invite",
    }
    saved = admin.patch(access_path, json=policy, headers=headers(admin))
    assert saved.status_code == 200, saved.text
    captcha = admin.get(captcha_path).json()["data"]
    changed = admin.patch(
        captcha_path,
        json={
            "expected_revision": captcha["revision"],
            "provider": captcha["provider"],
            "providers": {},
            "rules": {**captcha["rules"], "registration": True},
        },
        headers=headers(admin),
    )
    assert changed.status_code == 200, changed.text
    issued = admin.post(invitations, json={"days_valid": 1}, headers=headers(admin))
    assert issued.status_code == 200
    assert issued.json()["data"]["expires_at"] is not None
    batch = invitations + "/batch"
    for payload in (
        {"count": 0, "expires_at": None},
        {"count": 101, "expires_at": None},
        {"count": 1, "expires_at": "2020-01-01T00:00:00Z"},
        {"count": 1, "expires_at": "2099-01-01T00:00:00"},
    ):
        assert admin.post(batch, json=payload, headers=headers(admin)).status_code == 422
    deadline = (datetime.now(UTC) + timedelta(hours=5, minutes=20)).replace(microsecond=0)
    timed = admin.post(
        batch, json={"count": 2, "expires_at": deadline.isoformat()}, headers=headers(admin)
    )
    assert timed.status_code == 200
    timed_items = timed.json()["data"]["items"]
    assert len({item["code"] for item in timed_items}) == 2
    assert all(datetime.fromisoformat(item["expires_at"]) == deadline for item in timed_items)
    issued = admin.post(batch, json={"count": 3, "expires_at": None}, headers=headers(admin))
    assert issued.status_code == 200
    permanent = issued.json()["data"]["items"]
    assert len({item["code"] for item in permanent}) == 3
    assert all(item["expires_at"] is None for item in permanent)
    invite = permanent[0]
    listing = admin.get(invitations)
    assert all(item["code"] not in listing.text for item in [*permanent, *timed_items])
    suffix = uuid4().hex[:10]
    with (
        TestClient(create_app(settings)) as first,
        TestClient(create_app(settings)) as second,
    ):
        codes = []
        for index, browser in enumerate((first, second)):
            payload = {
                "username": f"QA_{suffix}_{index}",
                "display_name": "Registration QA",
                "email": f"QA_{suffix}_{index}@example.test",
                "password": PASSWORD,
                "invite_code": invite["code"],
            }
            req_headers = headers(browser)
            assert (
                browser.post(
                    registration + "/request", json=payload, headers=req_headers
                ).status_code
                == 403
            )
            client_id = str(uuid4())
            challenge = browser.post(
                "/v1/reader/captcha/challenge",
                json={"action": "registration", "client_id": client_id},
                headers={"Origin": ORIGIN},
            ).json()["data"]
            queued = browser.post(
                registration + "/request",
                json={
                    **payload,
                    "captcha": {
                        "challenge_id": challenge["challenge_id"],
                        "client_id": client_id,
                        "answer": "QA42",
                    },
                },
                headers=req_headers,
            )
            assert queued.status_code == 200, queued.text
            assert queued.json()["data"]["status"] == "queued"
            assert not browser.get("/v1/auth/session").json()["data"]["authenticated"]
            assert await deliver_registration(settings) == {"processed": 1}
            status = browser.get(registration + "/status").json()["data"]
            assert status["status"] == "sent"
            content = message_from_bytes(messages[-1], policy=email_policy.default)
            assert content["Subject"] == "注册自定义模板"
            code = re.search(r"[0-9]{6}", content.get_body(preferencelist=("plain",)).get_content())
            assert code is not None
            codes.append({"request_id": status["request_id"], "code": code.group()})
        results = await asyncio.gather(
            asyncio.to_thread(
                first.post, registration + "/confirm", json=codes[0], headers=headers(first)
            ),
            asyncio.to_thread(
                second.post, registration + "/confirm", json=codes[1], headers=headers(second)
            ),
        )
        assert sorted(response.status_code for response in results) == [200, 422]
        winner = next(i for i, response in enumerate(results) if response.status_code == 200)
        user = results[winner].json()["data"]["user"]
        assert user["username"] == f"qa_{suffix}_{winner}"
        assert user["role"] == "user" and user["permissions"] == {}
        browser = (first, second)[winner]
        account = browser.get("/v1/account/profile").json()["data"]
        assert (
            account["email_verified"] is True and account["email_verification_source"] == "mailbox"
        )
        redundant = browser.post(
            "/v1/account/email-verification/request",
            json={"operation_id": str(uuid4()), "email": account["email"].upper()},
            headers=headers(browser),
        )
        assert redundant.status_code == 409 and redundant.json()["code"] == 40976
        assert await deliver(settings) == {"processed": 0}
        assert browser.get("/v1/admin/session").status_code == 403
        assert (
            browser.post(
                registration + "/confirm", json=codes[winner], headers=headers(browser)
            ).status_code
            == 422
        )
        await deliver_notifications(settings)
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                published = (
                    await session.scalars(
                        select(NotificationEvent.event_type).where(
                            NotificationEvent.resource_type == "user",
                            NotificationEvent.resource_id == user["id"],
                        )
                    )
                ).all()
                assert list(published) == [REGISTRATION_SUCCEEDED]
                notices = (
                    await session.execute(
                        select(NotificationEvent, NotificationInbox, User)
                        .join(NotificationInbox, NotificationInbox.event_id == NotificationEvent.id)
                        .join(User, User.id == NotificationInbox.user_id)
                        .where(NotificationEvent.resource_id == user["id"])
                    )
                ).all()
                assert notices
                assert all(
                    event.event_type == REGISTRATION_SUCCEEDED
                    and target.role == "admin"
                    and user["username"] in notice.title
                    for event, notice, target in notices
                )
        finally:
            await database.close()
        inbox = "/v1/account/notifications/inbox"
        assert browser.get(inbox).json()["data"]["items"] == []
        state = admin.get("/v1/admin/notifications/state").json()["data"]
        routes = []
        for route in state["routes"]:
            item = {key: value for key, value in route.items() if key != "id"}
            if item["event_type"] == USER_CREATED:
                item.update(recipient_type="user", recipient_value=user["id"])
            routes.append(item)
        # Leave the default administrator recipient in place and add a member
        # rule; the existing registration event must not be redispatched.
        routes.append(
            {
                "event_type": REGISTRATION_SUCCEEDED,
                "recipient_type": "role",
                "recipient_value": "user",
                "platform_id": "in-app",
            }
        )
        policy_saved = admin.patch(
            "/v1/admin/notifications/routes",
            json={"expected_revision": state["revision"], "routes": routes},
            headers=headers(admin),
        )
        assert policy_saved.status_code == 200, policy_saved.text
        created = admin.post(
            "/v1/admin/users",
            json={
                "operation_id": str(uuid4()),
                "username": f"qa_notice_{suffix}",
                "display_name": "Account notice proof",
                "password": PASSWORD,
            },
            headers=headers(admin),
        )
        assert created.status_code == 201
        await deliver_notifications(settings)
        items = browser.get(inbox).json()["data"]["items"]
        assert len(items) == 1
        notice = items[0]
        assert notice["title"] == f"新增用户 · qa_notice_{suffix}"
        assert not notice["href"] and "/admin/users/" not in notice["text"]
        assert browser.get("/v1/admin/notifications/inbox").status_code == 403
        admin_items = admin.get(inbox).json()["data"]["items"]
        admin_notice = next(item for item in admin_items if user["username"] in item["title"])
        assert admin_notice["href"] == f"/admin/users/{user['id']}"
        assert not any(item["title"] == notice["title"] for item in admin_items)
        assert browser.patch(inbox, json={"ids": []}, headers={"Origin": ORIGIN}).status_code == 403
        no_effect = browser.patch(
            inbox, json={"ids": [admin_notice["id"]]}, headers=headers(browser)
        )
        assert no_effect.status_code == 200 and no_effect.json()["data"]["unread"] == 1
        marked = browser.patch(inbox, json={"ids": [notice["id"]]}, headers=headers(browser))
        assert marked.status_code == 200 and marked.json()["data"]["unread"] == 0
        assert any(
            item["id"] == admin_notice["id"] and item["read_at"] is None
            for item in admin.get(inbox).json()["data"]["items"]
        )
    listed = {item["id"]: item for item in admin.get(invitations).json()["data"]["items"]}
    assert listed[invite["id"]]["consumed_at"] is not None
    assert listed[invite["id"]]["expires_at"] is None

    policy.update(
        expected_revision=changed.json()["data"]["revision"],
        registration_mode="open",
        registration_captcha=False,
    )
    opened = admin.patch(access_path, json=policy, headers=headers(admin))
    assert opened.status_code == 200
    assert opened.json()["data"]["mail_profile_id"] == access["mail_profile_id"]
    assert opened.json()["data"]["email_verification_captcha"] is True
    with TestClient(create_app(settings)) as browser:
        # In open mode a new address can sign up without an invitation. A duplicate
        # gets the same request response until mailbox ownership has been proven.
        payload = {
            "username": f"qa_open_{suffix}",
            "display_name": "Open registration QA",
            "email": f"QA_{suffix}_{winner}@example.test",
            "password": PASSWORD,
        }
        req_headers = headers(browser)
        assert (
            browser.post(
                registration + "/request", json={**payload, "role": "admin"}, headers=req_headers
            ).status_code
            == 422
        )
        queued = browser.post(registration + "/request", json=payload, headers=req_headers)
        assert queued.status_code == 200 and queued.json()["data"]["status"] == "queued"
        assert await deliver_registration(settings) == {"processed": 1}
        message = message_from_bytes(messages[-1], policy=email_policy.default)
        code = re.search(r"[0-9]{6}", message.get_body(preferencelist=("plain",)).get_content())
        assert code is not None
        result = browser.post(
            registration + "/confirm",
            json={"request_id": queued.json()["data"]["request_id"], "code": code.group()},
            headers=req_headers,
        )
        assert result.status_code == 409
        assert browser.get("/v1/auth/session").json()["data"]["authenticated"] is False
    with TestClient(create_app(settings)) as browser:
        req_headers = headers(browser)
        queued = browser.post(
            registration + "/request",
            json={**payload, "email": f"open_{suffix}@example.test"},
            headers=req_headers,
        )
        assert queued.status_code == 200
        assert await deliver_registration(settings) == {"processed": 1}
        message = message_from_bytes(messages[-1], policy=email_policy.default)
        code = re.search(r"[0-9]{6}", message.get_body(preferencelist=("plain",)).get_content())
        assert code is not None
        created = browser.post(
            registration + "/confirm",
            json={"request_id": queued.json()["data"]["request_id"], "code": code.group()},
            headers=req_headers,
        )
        assert created.status_code == 200 and created.json()["data"]["user"]["role"] == "user"

    return f"qa_{suffix}_{winner}"


def save_security_template(admin: TestClient, event: str, subject: str) -> None:
    state = admin.get("/v1/admin/notifications/state").json()["data"]
    row = next(
        item
        for item in state["templates"]
        if item["event_type"] == event and item["locale"] == "zh-CN"
    )
    assert row["platform_id"] == "email"
    payload = {
        "expected_revision": state["revision"],
        "event_type": event,
        "platform_id": "email",
        "locale": "zh-CN",
        "subject": subject,
        "text": "重置码：{{verification.code}}"
        if event != "security.password_reset_completed"
        else "密码已重置",
        "html": "<p>{{verification.code}}</p>"
        if event != "security.password_reset_completed"
        else "<p>密码已重置</p>",
        "html_enabled": True,
        "enabled": True,
    }
    if event == "security.password_recovery":
        rejected = admin.patch(
            "/v1/admin/notifications/templates",
            json={**payload, "subject": "{{verification.code}}"},
            headers=headers(admin),
        )
        assert rejected.status_code == 422
    saved = admin.patch("/v1/admin/notifications/templates", json=payload, headers=headers(admin))
    assert saved.status_code == 200, saved.text


async def verify_password_recovery(
    admin: TestClient, settings: Settings, messages: list[bytes], username: str
) -> None:
    recovery = "/v1/auth/password-recovery"
    access = "/v1/admin/access/settings"
    save_security_template(admin, "security.password_recovery", "找回密码自定义模板")
    save_security_template(admin, "security.password_reset_completed", "密码已重置自定义模板")

    def policy(enabled: bool) -> None:
        state = admin.get(access).json()["data"]
        changed = admin.patch(
            access,
            json={"expected_revision": state["revision"], "password_recovery_enabled": enabled},
            headers=headers(admin),
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["data"]["password_recovery_enabled"] == enabled

    with (
        TestClient(create_app(settings)) as browser,
        TestClient(create_app(settings)) as unrelated,
        TestClient(create_app(settings)) as active,
        TestClient(create_app(settings)) as retry,
    ):
        assert browser.get(recovery + "/options").json()["data"]["enabled"] is False
        assert (
            browser.post(
                recovery + "/request", json={"identifier": username}, headers=headers(browser)
            ).status_code
            == 403
        )
        policy(True)
        assert browser.get(recovery + "/options").json()["data"]["enabled"] is True
        assert (
            browser.post(
                recovery + "/request", json={"identifier": username}, headers={"Origin": ORIGIN}
            ).status_code
            == 403
        )
        previous = len(messages)
        missing = unrelated.post(
            recovery + "/request",
            json={"identifier": "missing@example.test"},
            headers=headers(unrelated),
        )
        unverified = retry.post(
            recovery + "/request",
            json={"identifier": "changed@example.test"},
            headers=headers(retry),
        )
        assert missing.status_code == unverified.status_code == 200
        assert await deliver_recovery(settings) == {"processed": 0}
        assert len(messages) == previous

        signed_in(active, username)
        queued = browser.post(
            recovery + "/request", json={"identifier": username}, headers=headers(browser)
        )
        assert queued.status_code == 200 and queued.json() == missing.json() == unverified.json()
        assert (
            browser.post(
                recovery + "/request", json={"identifier": username}, headers=headers(browser)
            ).status_code
            == 429
        )
        assert await deliver_recovery(settings) == {"processed": 1}
        mail = message_from_bytes(messages[-1], policy=email_policy.default)
        assert mail["Subject"] == "找回密码自定义模板"
        code = re.search(
            r"重置码：([A-Za-z0-9_-]{32})", mail.get_body(preferencelist=("plain",)).get_content()
        )
        assert code is not None
        assert code.group(1) in mail.get_body(preferencelist=("html",)).get_content()
        new_password = "QA-recovered-password-2026!"
        data = {"code": code.group(1), "new_password": new_password}
        assert (
            unrelated.post(recovery + "/confirm", json=data, headers=headers(unrelated)).status_code
            == 422
        )
        assert (
            browser.post(
                recovery + "/confirm", json={**data, "code": "x" * 32}, headers=headers(browser)
            ).status_code
            == 422
        )
        reset = browser.post(recovery + "/confirm", json=data, headers=headers(browser))
        assert reset.status_code == 200, reset.text
        assert (
            browser.post(recovery + "/confirm", json=data, headers=headers(browser)).status_code
            == 422
        )
        assert active.get("/v1/auth/session").json()["data"]["authenticated"] is False
        assert browser.get("/v1/auth/session").json()["data"]["authenticated"] is False
        assert await deliver_recovery(settings) == {"processed": 1}
        notice = message_from_bytes(messages[-1], policy=email_policy.default)
        assert notice["Subject"] == "密码已重置自定义模板"
        assert notice["Message-ID"] != mail["Message-ID"]
        assert code.group(1) not in notice.as_string()
        assert (
            active.post(
                "/v1/auth/login",
                json={"username": username, "password": PASSWORD},
                headers=headers(active),
            ).status_code
            == 401
        )
        signed_in(active, username, password=new_password)

        with TestClient(create_app(settings)) as fresh:
            assert (
                fresh.post(
                    recovery + "/request", json={"identifier": username}, headers=headers(fresh)
                ).status_code
                == 200
            )
            assert await deliver_recovery(settings) == {"processed": 1}
            second = message_from_bytes(messages[-1], policy=email_policy.default)
            code = re.search(
                r"重置码：([A-Za-z0-9_-]{32})",
                second.get_body(preferencelist=("plain",)).get_content(),
            )
            assert code is not None
            policy(False)
            assert (
                fresh.post(
                    recovery + "/confirm",
                    json={**data, "code": code.group(1)},
                    headers=headers(fresh),
                ).status_code
                == 403
            )
            policy(True)
            assert (
                fresh.post(
                    recovery + "/confirm",
                    json={**data, "code": code.group(1)},
                    headers=headers(fresh),
                ).status_code
                == 422
            )

    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session_factory() as session:
            user = await session.scalar(select(User).where(User.username == username))
            assert user is not None and user.key_epoch == 2 and user.auth_version == 2
    finally:
        await database.close()


@pytest.mark.skipif(
    os.environ.get("RUN_DATABASE_TESTS") != "1",
    reason="Dedicated PostgreSQL test database required",
)
def test_email_verification_is_one_time_rate_limited_and_clears_after_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = load_settings(ROOT / "config.test.local.toml")
    original_url = make_url(original.database.url.get_secret_value())
    assert original_url.database == "everunfold_test"
    name = "everunfold_email_verify_" + uuid4().hex[:12]
    raw = tomllib.loads((ROOT / "config.test.local.toml").read_text())
    raw["database"]["url"] = original_url.set(database=name).render_as_string(hide_password=False)
    raw["redis"]["namespace_scope"] = "email-verify-" + uuid4().hex
    raw["frontends"] = {}
    raw["cors"]["allowed_origins"] = [ORIGIN]
    config_file = tmp_path / "backend.local.toml"
    config_file.write_text(toml_text(raw))
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DATABASE_URL", "REDIS_URL", "EVERUNFOLD_ADMIN_PASSWORD"}
    }
    settings = load_settings(config_file)
    monkeypatch.setenv(settings.auth.application_master_key_env, "test-master-key-" * 4)
    username = "verify_" + uuid4().hex
    delegated_name = username + "_manager"
    try:
        initialized = subprocess.run(
            [sys.executable, "init.database.py", "--config", str(config_file)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert initialized.returncode == 0, initialized.stderr
        asyncio.run(seed_admin(settings, username, PASSWORD))
        asyncio.run(seed_admin(settings, delegated_name, PASSWORD))
        monkeypatch.setattr(
            "app.modules.captcha.service.generate_image",
            lambda: ("QA42", "data:image/png;base64,AA=="),
        )
        with (
            smtp_server() as (port, messages),
            TestClient(create_app(settings)) as client,
        ):
            signed_in(client, username)
            access_path = "/v1/admin/access/settings"
            request_path = "/v1/account/email-verification/request"
            request_prefix = "/v1/account/email-verification/"
            captcha_path = "/v1/reader/captcha/challenge"

            def email_captcha() -> dict[str, str]:
                client_id = str(uuid4())
                response = client.post(
                    captcha_path,
                    json={"action": "email_verification", "client_id": client_id},
                    headers={"Origin": ORIGIN},
                )
                assert response.status_code == 200
                data = response.json()["data"]
                assert data["required"] is True
                return {
                    "challenge_id": data["challenge_id"],
                    "client_id": client_id,
                    "answer": "QA42",
                }

            async def exercise() -> None:
                database = Database(settings.database.url.get_secret_value())
                try:
                    async with database.session_factory() as session:
                        user = await session.scalar(select(User).where(User.username == username))
                        assert user is not None
                        await MailSettingsService(SettingsService(session, settings)).save(
                            SaveMailSettings(
                                expected_revision=0,
                                profiles=[
                                    MailSenderProfileInput(
                                        id=uuid4(),
                                        name="系统通知",
                                        enabled=True,
                                        is_default=True,
                                        value=preferences(port, enabled=True),
                                    )
                                ],
                            ),
                            user.id,
                        )
                        await session.execute(
                            update(User)
                            .where(User.username == delegated_name)
                            .values(
                                role="user",
                                grants={
                                    "everunfold": {
                                        "users:manage": "all",
                                        "settings:read": "all",
                                        "settings:write": "all",
                                    }
                                },
                            )
                        )
                        await session.commit()
                    operation_id = uuid4()
                    template_state = client.get("/v1/admin/notifications/state").json()["data"]
                    assert any(
                        item["id"] == "security.email_verification"
                        for item in template_state["events"]
                    )
                    site_name = template_state["site_variables"]["name"]
                    template = {
                        "expected_revision": template_state["revision"],
                        "event_type": "security.email_verification",
                        "platform_id": "email",
                        "locale": "zh-CN",
                        "subject": "{{site.name}} · 自定义邮箱验证",
                        "text": "本地测试码：{{verification.code}}（{{verification.purpose}}）",
                        "html": "<p>{{site.name}}：<strong>{{verification.code}}</strong></p>",
                        "html_enabled": True,
                        "enabled": True,
                    }
                    invalid = client.patch(
                        "/v1/admin/notifications/templates",
                        json={**template, "text": "没有验证码"},
                        headers=headers(client),
                    )
                    assert invalid.status_code == 422
                    for unsafe_html in (
                        "<p>没有验证码</p>",
                        '<img src="https://example.test/{{verification.code}}">',
                        "<script>{{verification.code}}</script>",
                    ):
                        invalid = client.patch(
                            "/v1/admin/notifications/templates",
                            json={**template, "html": unsafe_html},
                            headers=headers(client),
                        )
                        assert invalid.status_code == 422
                    saved_template = client.patch(
                        "/v1/admin/notifications/templates",
                        json=template,
                        headers=headers(client),
                    )
                    assert saved_template.status_code == 200, saved_template.text
                    access = client.get(access_path).json()["data"]
                    sender = access["mail_profiles"][0]["id"]
                    policy = {
                        "expected_revision": access["revision"],
                        "mail_profile_id": sender,
                    }
                    saved = client.patch(access_path, json=policy, headers=headers(client))
                    assert saved.status_code == 200
                    assert saved.json()["data"]["mail_profile_id"] == sender
                    assert (
                        client.patch(access_path, json=policy, headers=headers(client)).status_code
                        == 409
                    )
                    captcha_path = "/v1/admin/captcha"
                    captcha = client.get(captcha_path).json()["data"]
                    change_rule = {
                        "expected_revision": captcha["revision"],
                        "provider": captcha["provider"],
                        "providers": {},
                        "rules": {**captcha["rules"], "email_verification": True},
                    }
                    configured = client.patch(
                        captcha_path, json=change_rule, headers=headers(client)
                    )
                    assert configured.status_code == 200, configured.text
                    payload = {"operation_id": str(operation_id), "email": "verified@example.test"}
                    refused = client.post(request_path, json=payload, headers=headers(client))
                    assert refused.status_code == 403
                    queued = client.post(
                        request_path,
                        json={**payload, "captcha": email_captcha()},
                        headers=headers(client),
                    )
                    assert queued.status_code == 200
                    assert queued.json()["data"]["status"] == "queued"
                    status_path = request_prefix + str(operation_id)
                    assert client.get(status_path).json()["data"]["status"] == "queued"
                    retry = client.post(
                        request_path,
                        json={**payload, "operation_id": str(uuid4()), "captcha": email_captcha()},
                        headers=headers(client),
                    )
                    assert retry.status_code == 429 and 0 < int(retry.headers["Retry-After"]) <= 60
                    async with database.session_factory() as session:
                        user = await session.scalar(select(User).where(User.username == username))
                        assert user is not None
                        requested = await EmailVerificationService(session, settings.auth).request(
                            user,
                            EmailVerificationRequest(
                                operation_id=operation_id,
                                email="verified@example.test",
                            ),
                        )
                        assert requested.status == "queued"
                        row = await session.get(EmailVerification, operation_id)
                        assert row is not None and row.delivery_code.startswith("v1:")
                        code = open_code(
                            settings.auth, EMAIL_VERIFICATION, operation_id, row.delivery_code
                        )
                        assert code.isdigit() and len(code) == 6
                        with pytest.raises(AuthFailure) as limited:
                            await EmailVerificationService(session, settings.auth).request(
                                user,
                                EmailVerificationRequest(
                                    operation_id=uuid4(),
                                    email="other@example.test",
                                ),
                            )
                        assert limited.value.status == 429
                    await deliver(settings)
                    assert len(messages) == 1
                    assert client.get(status_path).json()["data"]["status"] == "sent"
                    message = message_from_bytes(messages[0], policy=email_policy.default)
                    assert message["Subject"] == f"{site_name} · 自定义邮箱验证"
                    plain = message.get_body(preferencelist=("plain",)).get_content()
                    html = message.get_body(preferencelist=("html",)).get_content()
                    assert code in plain and "验证邮箱" in plain
                    assert code in html and site_name in html
                    async with database.session_factory() as session:
                        row = await session.get(EmailVerification, operation_id)
                        assert row is not None
                        assert row.status == "sent" and row.delivery_code == ""
                        user = await session.scalar(select(User).where(User.username == username))
                        assert user is not None
                        wrong = "000000" if code != "000000" else "111111"
                        with pytest.raises(AuthFailure):
                            await EmailVerificationService(session, settings.auth).confirm(
                                user,
                                EmailVerificationConfirm(
                                    request_id=operation_id,
                                    email="verified@example.test",
                                    code=wrong,
                                ),
                            )
                    async with database.session_factory() as session:
                        user = await session.scalar(select(User).where(User.username == username))
                        assert user is not None
                        verified = await EmailVerificationService(session, settings.auth).confirm(
                            user,
                            EmailVerificationConfirm(
                                request_id=operation_id,
                                email="verified@example.test",
                                code=code,
                            ),
                        )
                        assert isinstance(verified, AccountProfile)
                        assert verified.email == "verified@example.test"
                        assert verified.email_verified is True
                        assert verified.email_verification_source == "mailbox"
                        assert await session.scalar(
                            select(NotificationEvent.id).where(
                                NotificationEvent.event_type == EMAIL_VERIFIED,
                                NotificationEvent.subject_id == user.id,
                            )
                        )
                    async with database.session_factory() as session:
                        user = await session.scalar(select(User).where(User.username == username))
                        assert user is not None
                        auth = AuthService(
                            session,
                            settings.auth,
                            CapacityLimiter(2),
                        )
                        changed = await AccountsService(session, auth).save_profile(
                            user,
                            ProfileSave(
                                operation_id=uuid4(),
                                expected_revision=user.revision,
                                value=ProfileFields(
                                    display_name=user.display_name,
                                    email="changed@example.test",
                                ),
                            ),
                        )
                        assert changed.email_verified is False
                    review = f"/v1/admin/users/{changed.id}/email-verification"
                    with TestClient(create_app(settings)) as delegated:
                        member = signed_in(delegated, delegated_name)["user"]
                        assert delegated.get("/v1/admin/users").status_code == 200
                        assert delegated.get(access_path).status_code == 403
                        current = delegated.get("/v1/admin/captcha").json()["data"]
                        for action in ("login", "registration", "email_verification"):
                            denied = delegated.patch(
                                "/v1/admin/captcha",
                                json={
                                    "expected_revision": current["revision"],
                                    "provider": current["provider"],
                                    "providers": {},
                                    "rules": {
                                        **current["rules"],
                                        action: not current["rules"][action],
                                    },
                                },
                                headers=headers(delegated),
                            )
                            assert denied.status_code == 403 and denied.json()["code"] == 40374
                        member_path = f"/v1/admin/users/{member['id']}"
                        member_revision = delegated.get(member_path).json()["data"]["revision"]
                        forbidden = delegated.post(
                            member_path + "/email-verification",
                            json={
                                "operation_id": str(uuid4()),
                                "expected_revision": member_revision,
                                "action": "approve",
                                "reason": "Ordinary user management does not permit this",
                            },
                            headers=headers(delegated),
                        )
                        assert forbidden.status_code == 403
                        assert forbidden.json()["code"] == 40374
                    approved = client.post(
                        review,
                        json={
                            "operation_id": str(uuid4()),
                            "expected_revision": changed.revision,
                            "action": "approve",
                            "reason": "Verified through support",
                        },
                        headers=headers(client),
                    )
                    assert approved.status_code == 200
                    approval = approved.json()["data"]
                    assert approval["email_verification_source"] == "admin"
                    assert approval["email_verified"] is False
                    async with database.session_factory() as session:
                        await session.execute(
                            update(EmailVerification)
                            .where(EmailVerification.id == operation_id)
                            .values(created_at=datetime.now(UTC) - timedelta(minutes=2))
                        )
                        await session.commit()
                    replacement = client.post(
                        request_path,
                        json={**payload, "operation_id": str(uuid4()), "captcha": email_captcha()},
                        headers=headers(client),
                    )
                    assert replacement.status_code == 200
                    revoked = client.post(
                        review,
                        json={
                            "operation_id": str(uuid4()),
                            "expected_revision": approval["revision"],
                            "action": "revoke",
                            "reason": "Mailbox control lost",
                        },
                        headers=headers(client),
                    )
                    assert revoked.status_code == 200
                    assert revoked.json()["data"]["email_verification_source"] is None
                    replacement_id = replacement.json()["data"]["request_id"]
                    assert (
                        client.get(request_prefix + replacement_id).json()["data"]["status"]
                        == "expired"
                    )
                    assert await deliver(settings) == {"processed": 0}
                    async with database.session_factory() as session:
                        audit = await session.scalar(
                            select(AuthAuditEvent).where(
                                AuthAuditEvent.target_user_id == changed.id,
                                AuthAuditEvent.action == "email_review_revoke",
                            )
                        )
                        assert audit is not None and audit.user_id == changed.id
                        assert audit.details["reason"] == "Mailbox control lost"
                finally:
                    await database.close()

            asyncio.run(exercise())
            registered = asyncio.run(verify_invitation_registration(client, settings, messages))
            asyncio.run(verify_password_recovery(client, settings, messages, registered))
    finally:

        async def clean() -> None:
            connection = await asyncpg.connect(
                original_url.set(database="postgres", drivername="postgresql").render_as_string(
                    hide_password=False
                )
            )
            try:
                await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            finally:
                await connection.close()

        asyncio.run(clean())
