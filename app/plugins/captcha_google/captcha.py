from app.plugin_sdk import CaptchaProvider, StoredProvider, verify_site_token


async def verify(answer: str, settings: StoredProvider) -> bool:
    return await verify_site_token(
        "https://www.google.com/recaptcha/api/siteverify", answer, settings
    )


provider = CaptchaProvider(
    "google.recaptcha-v2", "Google reCAPTCHA v2", "core.captcha.google", verify
)
