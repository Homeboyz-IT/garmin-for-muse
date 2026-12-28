"""Unit tests for optional TLS/HTTPS configuration and fail-closed startup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from garmin_for_muse import main as app_main
from garmin_for_muse.config import ConfigError, Settings

TEST_HOST = "127.0.0.1"
TEST_API_KEY = "a" * 40


def _clear_tls_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GARMIN_TLS_CERT_FILE", raising=False)
    monkeypatch.delenv("GARMIN_TLS_KEY_FILE", raising=False)


def _set_base_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GARMIN_HOST", TEST_HOST)
    monkeypatch.setenv("GARMIN_PORT", "8421")
    monkeypatch.setenv("GARMIN_ALLOW_LOOPBACK", "true")
    monkeypatch.setenv("GARMIN_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("GARMIN_STATE_DIR", str(tmp_path / "state"))
    _clear_tls_env(monkeypatch)


def _write_mock_tls_files(tmp_path: Path) -> tuple[Path, Path]:
    cert_file = tmp_path / "tls.crt"
    key_file = tmp_path / "tls.key"
    cert_file.write_text("mock-tls-certificate\n", encoding="utf-8")
    key_file.write_text("mock-tls-key\n", encoding="utf-8")
    return cert_file, key_file


@pytest.mark.parametrize(
    ("cert_env", "key_env"),
    [
        (None, None),
        ("", ""),
        ("   ", "\t\n"),
    ],
)
def test_tls_unset_or_blank_keeps_http_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cert_env: str | None,
    key_env: str | None,
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    if cert_env is not None:
        monkeypatch.setenv("GARMIN_TLS_CERT_FILE", cert_env)
    if key_env is not None:
        monkeypatch.setenv("GARMIN_TLS_KEY_FILE", key_env)

    settings = Settings.from_env()
    assert settings.tls_cert_file is None
    assert settings.tls_key_file is None
    assert settings.tls_enabled is False
    assert settings.resolve_tls_files() is None
    settings.validate_runtime_security()


def test_tls_both_readable_files_enable_https(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", f"  {cert_file}  ")
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", f"  {key_file}  ")

    settings = Settings.from_env()
    assert settings.tls_enabled is True
    assert settings.resolve_tls_files() == (str(cert_file), str(key_file))
    settings.validate_runtime_security()


def test_tls_only_cert_set_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, _ = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))

    settings = Settings.from_env()
    assert settings.tls_enabled is False
    with pytest.raises(ConfigError, match="must be set together"):
        settings.resolve_tls_files()
    with pytest.raises(ConfigError, match="must be set together"):
        settings.validate_runtime_security()


def test_tls_only_key_set_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    _, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    assert settings.tls_enabled is False
    with pytest.raises(ConfigError, match="must be set together"):
        settings.resolve_tls_files()
    with pytest.raises(ConfigError, match="must be set together"):
        settings.validate_runtime_security()


def test_tls_missing_cert_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    _, key_file = _write_mock_tls_files(tmp_path)
    missing_cert = tmp_path / "missing.crt"
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(missing_cert))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_CERT_FILE does not exist"):
        settings.validate_runtime_security()


def test_tls_missing_key_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, _ = _write_mock_tls_files(tmp_path)
    missing_key = tmp_path / "missing.key"
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(missing_key))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_KEY_FILE does not exist"):
        settings.validate_runtime_security()


def test_tls_cert_directory_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    _, key_file = _write_mock_tls_files(tmp_path)
    cert_dir = tmp_path / "cert_dir"
    cert_dir.mkdir()
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_dir))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_CERT_FILE is not a regular file"):
        settings.validate_runtime_security()


def test_tls_key_directory_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, _ = _write_mock_tls_files(tmp_path)
    key_dir = tmp_path / "key_dir"
    key_dir.mkdir()
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_dir))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_KEY_FILE is not a regular file"):
        settings.validate_runtime_security()


def test_tls_unreadable_cert_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    real_open = Path.open

    def _deny_cert(self: Path, *args: object, **kwargs: object) -> object:
        if self == cert_file:
            raise PermissionError("simulated permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_cert)

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_CERT_FILE is not readable"):
        settings.validate_runtime_security()


def test_tls_unreadable_key_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    real_open = Path.open

    def _deny_key(self: Path, *args: object, **kwargs: object) -> object:
        if self == key_file:
            raise PermissionError("simulated permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_key)

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_KEY_FILE is not readable"):
        settings.validate_runtime_security()


def test_tls_empty_cert_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    cert_file.write_bytes(b"")
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_CERT_FILE is empty"):
        settings.validate_runtime_security()


def test_tls_empty_key_raises_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    key_file.write_bytes(b"")
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    with pytest.raises(ConfigError, match="GARMIN_TLS_KEY_FILE is empty"):
        settings.validate_runtime_security()


def test_build_uvicorn_kwargs_http_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    settings = Settings.from_env()
    settings.validate_runtime_security()

    kwargs = app_main.build_uvicorn_kwargs(settings)
    assert kwargs == {
        "host": TEST_HOST,
        "port": 8421,
        "workers": 1,
        "access_log": False,
    }
    assert "ssl_certfile" not in kwargs
    assert "ssl_keyfile" not in kwargs


def test_build_uvicorn_kwargs_https_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    settings = Settings.from_env()
    settings.validate_runtime_security()

    kwargs = app_main.build_uvicorn_kwargs(settings)
    assert kwargs == {
        "host": TEST_HOST,
        "port": 8421,
        "workers": 1,
        "access_log": False,
        "ssl_certfile": str(cert_file),
        "ssl_keyfile": str(key_file),
    }


def test_main_starts_http_without_ssl_kwargs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    fake_app = object()
    create_app_mock = MagicMock(return_value=fake_app)
    uvicorn_run_mock = MagicMock()
    monkeypatch.setattr(app_main, "create_app", create_app_mock)
    monkeypatch.setattr(app_main.uvicorn, "run", uvicorn_run_mock)

    app_main.main()

    create_app_mock.assert_called_once()
    uvicorn_run_mock.assert_called_once_with(
        fake_app,
        host=TEST_HOST,
        port=8421,
        workers=1,
        access_log=False,
    )


def test_main_starts_https_with_ssl_kwargs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)
    monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))

    fake_app = object()
    create_app_mock = MagicMock(return_value=fake_app)
    uvicorn_run_mock = MagicMock()
    monkeypatch.setattr(app_main, "create_app", create_app_mock)
    monkeypatch.setattr(app_main.uvicorn, "run", uvicorn_run_mock)

    app_main.main()

    create_app_mock.assert_called_once()
    uvicorn_run_mock.assert_called_once_with(
        fake_app,
        host=TEST_HOST,
        port=8421,
        workers=1,
        access_log=False,
        ssl_certfile=str(cert_file),
        ssl_keyfile=str(key_file),
    )


@pytest.mark.parametrize(
    "case",
    ["only_cert", "only_key", "missing_cert", "unreadable_key"],
)
def test_main_fails_closed_on_invalid_tls_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    _set_base_env(monkeypatch, tmp_path)
    cert_file, key_file = _write_mock_tls_files(tmp_path)

    if case == "only_cert":
        monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
        expected_msg = "must be set together"
    elif case == "only_key":
        monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))
        expected_msg = "must be set together"
    elif case == "missing_cert":
        monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(tmp_path / "absent.crt"))
        monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))
        expected_msg = "GARMIN_TLS_CERT_FILE does not exist"
    else:
        monkeypatch.setenv("GARMIN_TLS_CERT_FILE", str(cert_file))
        monkeypatch.setenv("GARMIN_TLS_KEY_FILE", str(key_file))
        expected_msg = "GARMIN_TLS_KEY_FILE is not readable"
        real_open = Path.open

        def _deny_key(self: Path, *args: object, **kwargs: object) -> object:
            if self == key_file:
                raise PermissionError("simulated permission denied")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _deny_key)

    create_app_mock = MagicMock()
    uvicorn_run_mock = MagicMock()
    monkeypatch.setattr(app_main, "create_app", create_app_mock)
    monkeypatch.setattr(app_main.uvicorn, "run", uvicorn_run_mock)

    with pytest.raises(SystemExit) as exc_info:
        app_main.main()

    assert exc_info.value.code == 2
    stderr = capsys.readouterr().err
    assert "Configuration error:" in stderr
    assert expected_msg in stderr
    create_app_mock.assert_not_called()
    uvicorn_run_mock.assert_not_called()
