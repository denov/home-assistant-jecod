"""The shipped ESPHome proxy config, proxy/jecod-proxy.example.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml

PROXY = Path(__file__).resolve().parents[1] / "proxy"


class _Loader(yaml.SafeLoader):
    """Reads ESPHome's `!secret NAME` as ("secret", NAME)."""


_Loader.add_constructor("!secret", lambda loader, node: ("secret", loader.construct_scalar(node)))


def _secrets_used(node) -> set[str]:
    if isinstance(node, tuple) and node[:1] == ("secret",):
        return {node[1]}
    if isinstance(node, dict):
        return set().union(*map(_secrets_used, node.values()))
    if isinstance(node, list):
        return set().union(*map(_secrets_used, node))
    return set()


CONFIG = yaml.load((PROXY / "jecod-proxy.example.yaml").read_text(), Loader=_Loader)


def test_the_fallback_hotspot_has_a_password():
    """The captive portal on the fallback hotspot can change the proxy's WiFi settings."""
    assert "captive_portal" in CONFIG
    assert CONFIG["wifi"]["ap"].get("password")


def test_the_example_fallback_password_cant_be_built():
    """ESPHome takes 8-64 characters: a placeholder it accepted would be a published password."""
    password = yaml.safe_load((PROXY / "secrets.example.yaml").read_text())["fallback_password"]
    assert not 8 <= len(password) <= 64


def test_every_secret_is_in_the_secrets_example():
    example = yaml.safe_load((PROXY / "secrets.example.yaml").read_text())
    assert _secrets_used(CONFIG) <= example.keys()
