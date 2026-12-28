"""Contract tests for systemd packaging, logrotate, .env.example, and repository hygiene."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEMD_DIR = REPO_ROOT / "packaging" / "systemd"
EXAMPLES_DIR = SYSTEMD_DIR / "examples"
LOGROTATE_TMPL = REPO_ROOT / "packaging" / "logrotate" / "garmin-for-muse.logrotate.tmpl"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

REQUIRED_HARDENING_DIRECTIVES = (
    "NoNewPrivileges=yes",
    "ProtectSystem=strict",
    "ProtectHome=yes",
    "PrivateTmp=yes",
    "PrivateDevices=yes",
    "ProtectKernelTunables=yes",
    "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes",
    "ProtectControlGroups=yes",
    "ProtectClock=yes",
    "ProtectHostname=yes",
    "RestrictNamespaces=yes",
    "RestrictRealtime=yes",
    "RestrictSUIDSGID=yes",
    "RestrictAddressFamilies=AF_INET AF_INET6",
    "LockPersonality=yes",
    "CapabilityBoundingSet=",
    "AmbientCapabilities=",
    "SystemCallFilter=@system-service",
    "SystemCallFilter=~@privileged @resources",
    "SystemCallArchitectures=native",
    "ReadWritePaths=/var/lib/garmin-for-muse",
    "ReadOnlyPaths=/etc/garmin-for-muse /opt/garmin-for-muse",
    "UMask=0077",
)

REQUIRED_SHOWCASE_FILES = (
    "LICENSE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "README.md",
    "docs/api-contract.md",
    "docs/vm-muse-setup.md",
    ".github/workflows/ci.yml",
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_CGNAT_IP_RE = re.compile(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")
_RFC1918_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"
)
_MESH_IPV6_RE = re.compile(r"\bfd7a:115c:a1e0:[0-9a-fA-F:]+")
_MESH_DOMAIN_RE = re.compile(r"\b[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.ts\.net\b")


def test_primary_systemd_unit_defaults_and_hardening() -> None:
    unit = (SYSTEMD_DIR / "garmin-for-muse.service").read_text(encoding="utf-8")

    for expected in (
        "User=garmin-for-muse",
        "Group=garmin-for-muse",
        "WorkingDirectory=/var/lib/garmin-for-muse",
        "StateDirectory=garmin-for-muse",
        "StateDirectoryMode=0700",
        "EnvironmentFile=/etc/garmin-for-muse/garmin-for-muse.env",
        "Environment=GARMIN_HOST=127.0.0.1",
        "Environment=GARMIN_PORT=8421",
        "Environment=GARMIN_ALLOW_LOOPBACK=true",
        "Environment=GARMIN_READ_ONLY=true",
        "Environment=GARMIN_LOOPBACK_HEALTH_ENABLED=false",
        "ExecStart=/opt/garmin-for-muse/.venv/bin/garmin-for-muse",
        "systemd.exec(5)",
    ):
        assert expected in unit, f"Missing {expected!r} in garmin-for-muse.service"

    # Optional TLS must only appear in comments, never as an active Environment= line.
    active_lines = [line.strip() for line in unit.splitlines() if not line.strip().startswith("#")]
    assert not any("GARMIN_TLS_CERT_FILE=" in line for line in active_lines)
    assert not any("GARMIN_TLS_KEY_FILE=" in line for line in active_lines)
    assert "GARMIN_TLS_CERT_FILE" in unit
    assert "GARMIN_TLS_KEY_FILE" in unit

    for directive in REQUIRED_HARDENING_DIRECTIVES:
        assert directive in unit, f"Missing hardening directive {directive!r}"

    assert "MemoryDenyWriteExecute=" not in unit
    for placeholder in ("<", ">", "{{", "}}"):
        assert placeholder not in unit


def test_optional_example_systemd_units() -> None:
    expected_units = (
        "garmin-for-muse-morning-sync.service",
        "garmin-for-muse-morning-sync.timer",
        "garmin-for-muse-activity-sync.service",
        "garmin-for-muse-activity-sync.timer",
    )
    for name in expected_units:
        path = EXAMPLES_DIR / name
        assert path.is_file(), f"Missing example unit: {path}"
        content = path.read_text(encoding="utf-8")
        assert "Optional example" in content
        if name.endswith(".service"):
            assert "Environment=GARMIN_READ_ONLY=true" in content
            for directive in REQUIRED_HARDENING_DIRECTIVES:
                assert directive in content, f"Missing {directive!r} in {name}"
            assert "MemoryDenyWriteExecute=" not in content
        if name.endswith(".timer"):
            assert "UTC" in content
            assert "Persistent=false" in content


def test_logrotate_template() -> None:
    content = LOGROTATE_TMPL.read_text(encoding="utf-8")
    for expected in (
        "/var/lib/garmin-for-muse/audit.jsonl",
        "weekly",
        "rotate 12",
        "compress",
        "delaycompress",
        "missingok",
        "notifempty",
        "copytruncate",
        "create 0600 garmin-for-muse garmin-for-muse",
    ):
        assert expected in content


def test_env_example_loopback_first_defaults() -> None:
    content = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "GARMIN_HOST=127.0.0.1" in content
    assert "GARMIN_PORT=8421" in content
    assert "GARMIN_ALLOW_LOOPBACK=true" in content
    assert "# GARMIN_READ_ONLY=true" in content
    assert "# GARMIN_TLS_CERT_FILE=" in content
    assert "# GARMIN_TLS_KEY_FILE=" in content
    assert "# GARMIN_LOOPBACK_HEALTH_ENABLED=false" in content
    assert "GARMIN_TIMEZONE=UTC" in content


def test_required_showcase_files_exist() -> None:
    for rel in REQUIRED_SHOWCASE_FILES:
        path = REPO_ROOT / rel
        assert path.is_file(), f"Missing required file: {rel}"

    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "Homeboyz-IT" in license_text


def test_no_secrets_or_private_ips_in_source_docs_and_packaging() -> None:
    root_files = (
        "README.md",
        "SECURITY.md",
        "CONTRIBUTING.md",
        "CHANGELOG.md",
        ".env.example",
        "LICENSE",
        "pyproject.toml",
    )
    candidates: list[tuple[Path, bool]] = []
    for rel in root_files:
        path = REPO_ROOT / rel
        if path.is_file():
            candidates.append((path, False))
    for subdir in ("src", "docs", "packaging", ".github", "tests"):
        base = REPO_ROOT / subdir
        if not base.exists():
            continue
        is_test_dir = subdir == "tests"
        for file_path in sorted(base.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts:
                continue
            candidates.append((file_path, is_test_dir))

    for file_path, is_test_dir in candidates:
        text = file_path.read_text(encoding="utf-8")
        assert not _PEM_RE.search(text), f"PEM private key found in {file_path}"
        if not is_test_dir:
            assert not _JWT_RE.search(text), f"JWT found in {file_path}"
        for line in text.splitlines():
            assert not _CGNAT_IP_RE.search(line), f"CGNAT IP found in {file_path}: {line}"
            if is_test_dir:
                continue
            # Allow CIDR network notation (/48) for mesh IPv6 documentation and constants.
            if "/48" not in line:
                assert not _MESH_IPV6_RE.search(line), f"Mesh IPv6 literal found in {file_path}: {line}"
            assert not _RFC1918_RE.search(line), f"RFC 1918 IP found in {file_path}: {line}"
            assert not _MESH_DOMAIN_RE.search(line), f"Mesh hostname found in {file_path}: {line}"
