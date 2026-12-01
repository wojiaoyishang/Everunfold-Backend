from app.plugin_sdk import CaptchaProvider, StoredProvider, verify_site_token


async def verify(answer: str, settings: StoredProvider) -> bool:
    return await verify_site_token(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify", answer, settings
    )


provider = CaptchaProvider(
    "cloudflare.turnstile", "Cloudflare Turnstile", "core.captcha.turnstile", verify
)
