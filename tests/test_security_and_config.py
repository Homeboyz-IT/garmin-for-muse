"""Tests for bind host validation, fail-closed auth, config defaults, and redaction."""

from __future__ import annotations

import ipaddress
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from garmin_for_muse.config import ConfigError, Settings
from garmin_for_muse.security import (
    REDACTED_VALUE,
    TAILSCALE_IPV4_NETWORK,
    SecurityConfigError,
    redact_secrets,
    validate_bind_host,
    verify_bearer_token,
)
from tests.conftest import TEST_API_KEY, build_test_app

_RFC6598_BASE_INT = (100 << 24) | (64 << 16)
_RFC6598_BROADCAST_INT = (100 << 24) | (127 << 16) | (255 << 8) | 255
_RFC6598_HOST_FIRST = str(ipaddress.IPv4Address((100 << 24) | (64 << 16) | 1))
_RFC6598_HOST_MID = str(ipaddress.IPv4Address((100 << 24) | (100 << 16) | (10 << 8) | 5))
_RFC6598_HOST_LAST = str(ipaddress.IPv4Address((100 << 24) | (127 << 16) | (255 << 8) | 254))
_RFC6598_BELOW_LOWER = str(ipaddress.IPv4Address((100 << 24) | (63 << 16) | (255 << 8) | 255))
_RFC6598_ABOVE_UPPER = str(ipaddress.IPv4Address((100 << 24) | (128 << 16)))


@pytest.mark.parametrize(
    "bad_host",
    ["", "*", "0.0.0.0", "::", "[::]", "8.8.8.8", "192.168.1.10", "example.com", "localhost"],
)
def test_rejects_public_wildcard_lan_and_hostname_even_with_allow_loopback(bad_host: str) -> None:
    with pytest.raises(SecurityConfigError):
        validate_bind_host(bad_host, allow_loopback=True)
    with pytest.raises(SecurityConfigError):
        validate_bind_host(bad_host, allow_loopback=False)


def test_tailscale_ipv4_network_boundaries() -> None:
    assert TAILSCALE_IPV4_NETWORK.prefixlen == 10
    assert int(TAILSCALE_IPV4_NETWORK.network_address) == _RFC6598_BASE_INT
    assert int(TAILSCALE_IPV4_NETWORK.broadcast_address) == _RFC6598_BROADCAST_INT


@pytest.mark.parametrize(
    "good_host",
    [_RFC6598_HOST_FIRST, _RFC6598_HOST_MID, _RFC6598_HOST_LAST, "fd7a:115c:a1e0::1"],
)
def test_accepts_tailscale_hosts(good_host: str) -> None:
    assert validate_bind_host(good_host) == good_host
    assert validate_bind_host(good_host, allow_loopback=False) == good_host


@pytest.mark.parametrize("out_of_range_host", [_RFC6598_BELOW_LOWER, _RFC6598_ABOVE_UPPER])
def test_rejects_adjacent_outside_rfc6598_bounds(out_of_range_host: str) -> None:
    with pytest.raises(SecurityConfigError):
        validate_bind_host(out_of_range_host, allow_loopback=True)
    with pytest.raises(SecurityConfigError):
        validate_bind_host(out_of_range_host, allow_loopback=False)


def test_loopback_allowed_by_default_and_rejected_when_disabled() -> None:
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("::1") == "::1"
    with pytest.raises(SecurityConfigError):
        validate_bind_host("127.0.0.1", allow_loopback=False)
    with pytest.raises(SecurityConfigError):
        validate_bind_host("::1", allow_loopback=False)


def test_settings_defaults_are_loopback_first_and_safe() -> None:
    settings = Settings(api_key=TEST_API_KEY)
    assert settings.host == "127.0.0.1"
    assert settings.port == 8421
    assert settings.allow_loopback is True
    assert settings.loopback_health_enabled is False
    assert settings.read_only is True
    assert settings.timezone == "UTC"
    assert settings.state_dir == Path("/var/lib/garmin-for-muse")


def test_from_env_empty_host_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GARMIN_HOST", "")
    monkeypatch.setenv("GARMIN_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("GARMIN_STATE_DIR", str(tmp_path))
    settings = Settings.from_env()
    with pytest.raises(SecurityConfigError):
        settings.validate_runtime_security()


def test_api_key_validation_fail_closed(tmp_path: Path) -> None:
    missing = Settings(host="127.0.0.1", api_key="", state_dir=tmp_path)
    with pytest.raises(ConfigError):
        missing.validate_runtime_security()

    short = Settings(host="127.0.0.1", api_key="short-key", state_dir=tmp_path)
    with pytest.raises(ConfigError):
        short.validate_runtime_security()

    key_file = tmp_path / "api_key"
    key_file.write_text(TEST_API_KEY + "\n", encoding="utf-8")
    from_file = Settings(host="127.0.0.1", api_key_file=str(key_file), state_dir=tmp_path)
    from_file.validate_runtime_security()


def test_bearer_token_verification() -> None:
    assert verify_bearer_token(f"Bearer {TEST_API_KEY}", TEST_API_KEY) is True
    assert verify_bearer_token(f"bearer {TEST_API_KEY}", TEST_API_KEY) is True
    assert verify_bearer_token(f"Bearer {'b' * 64}", TEST_API_KEY) is False
    assert verify_bearer_token(None, TEST_API_KEY) is False
    assert verify_bearer_token(f"Basic {TEST_API_KEY}", TEST_API_KEY) is False
    assert verify_bearer_token(f"Bearer {TEST_API_KEY}", "") is False


def test_http_middleware_fail_closed(tmp_path: Path) -> None:
    app_ok, _, storage_ok, _ = build_test_app(tmp_path / "ok", api_key=TEST_API_KEY)
    with TestClient(app_ok) as client:
        assert client.get("/health").status_code == 401
        assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/health", headers={"Authorization": f"Bearer {TEST_API_KEY}"}).status_code == 200
    storage_ok.close()

    app_bad, _, storage_bad, _ = build_test_app(tmp_path / "bad", api_key="")
    with TestClient(app_bad) as client:
        resp = client.get("/health", headers={"Authorization": f"Bearer {TEST_API_KEY}"})
        assert resp.status_code == 503
        assert resp.json()["error"] == "service_misconfigured"
    storage_bad.close()


def test_redact_secrets_masks_keys_bearer_and_jwt() -> None:
    fake_jwt = "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef"
    payload = {
        "di_token": fake_jwt,
        "password": "super-secret-password",
        "mfa_code": "123456",
        "nested": {
            "authorization": f"Bearer {TEST_API_KEY}",
            "note": f"Header was Bearer mysecret123 and jwt {fake_jwt}",
            "safe": "hello",
        },
    }
    redacted = redact_secrets(payload)
    assert redacted["di_token"] == REDACTED_VALUE
    assert redacted["password"] == REDACTED_VALUE
    assert redacted["mfa_code"] == REDACTED_VALUE
    assert redacted["nested"]["authorization"] == REDACTED_VALUE
    assert "mysecret123" not in redacted["nested"]["note"]
    assert fake_jwt not in redacted["nested"]["note"]
    assert redacted["nested"]["safe"] == "hello"
