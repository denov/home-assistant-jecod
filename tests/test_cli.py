"""tools/jecod_cli.py: finding the proxy's API key."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil

import pytest

pytest.importorskip("bleak_esphome")

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("jecod_cli", ROOT / "tools" / "jecod_cli.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="  # 32 zero bytes, not a real key


@pytest.fixture(autouse=True)
def no_env_key(monkeypatch):
    monkeypatch.delenv("JECOD_KEY", raising=False)


def proxy_dir(tmp_path: Path, config: str | None = None, secrets: str | None = None) -> Path:
    if config is not None:
        (tmp_path / "jecod-proxy.yaml").write_text(config)
    if secrets is not None:
        (tmp_path / "secrets.yaml").write_text(secrets)
    return tmp_path


def test_the_shipped_example_takes_its_key_from_secrets(tmp_path):
    shutil.copy(ROOT / "proxy" / "jecod-proxy.example.yaml", tmp_path / "jecod-proxy.yaml")
    (tmp_path / "secrets.yaml").write_text(f'api_key: "{KEY}"\nwifi_ssid: x\n')
    assert cli.proxy_key(tmp_path) == KEY


@pytest.mark.parametrize("given", [f'"{KEY}"', f"'{KEY}'", KEY, f"{KEY}  # the proxy's"])
def test_a_key_given_in_the_config(tmp_path, given):
    assert cli.proxy_key(proxy_dir(tmp_path, f"api:\n  encryption:\n    key: {given}\n")) == KEY


def test_a_missing_secret_says_where_to_put_it(tmp_path):
    folder = proxy_dir(tmp_path, "api:\n  encryption:\n    key: !secret api_key\n", "wifi_ssid: x\n")
    with pytest.raises(SystemExit, match="!secret api_key"):
        cli.proxy_key(folder)


def test_no_key(tmp_path):
    assert cli.proxy_key(tmp_path) is None  # no config
    assert cli.proxy_key(proxy_dir(tmp_path, "api:\n")) is None  # a proxy without encryption


def test_the_environment_comes_first(tmp_path, monkeypatch):
    monkeypatch.setenv("JECOD_KEY", "from-env")
    assert cli.proxy_key(proxy_dir(tmp_path, f'api:\n  encryption:\n    key: "{KEY}"\n')) == "from-env"
