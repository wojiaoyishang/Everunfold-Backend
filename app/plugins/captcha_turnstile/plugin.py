from app.plugin_sdk import PluginRegistry, define_plugin

from .captcha import provider


def setup(registry: PluginRegistry) -> None:
    registry.captcha.register(provider)


plugin = define_plugin(setup=setup)
