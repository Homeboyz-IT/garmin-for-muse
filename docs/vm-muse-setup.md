# VM Muse Setup, Hardening, and Operations Guide

This guide walks through deploying `garmin-for-muse` (v0.1.0) on a **Muse VM** using local loopback (`127.0.0.1:8421`), strict `systemd` hardening, and read-only defaults.

An optional secondary profile for deploying on a remote VPS over a private mesh (such as Tailscale) is documented at the end of this guide.

## 1. Architecture Overview (VM Muse First)

By default, `garmin-for-muse` runs as a single-process Python service (`workers=1`) bound strictly to the VM's local loopback interface:

- **Listen address**: `http://127.0.0.1:8421` (`GARMIN_ALLOW_LOOPBACK=true`)
- **Public network exposure**: none (wildcard `0.0.0.0`, `::`, public, and LAN addresses are rejected at startup)
- **Authentication**: fail-closed `Authorization: Bearer <GARMIN_API_KEY>` on every route (including `/health`)
- **Default safety mode**: `GARMIN_READ_ONLY=true`
- **Loopback health probe**: disabled by default (`GARMIN_LOOPBACK_HEALTH_ENABLED=false`)

## 2. Prerequisites

- Linux VM with `systemd`
- Python `>= 3.12` (with `venv` support)
- `openssl` (for generating the API key)
- A Garmin Connect account (used only once for the interactive OAuth/MFA bootstrap; passwords are never stored)

## 3. Dedicated User and Directory Layout

Create an unprivileged system account and directories with strict permissions:

```bash
sudo useradd --system --home-dir /var/lib/garmin-for-muse --shell /usr/sbin/nologin --user-group garmin-for-muse

sudo install -d -o root -g root -m 0755 /opt/garmin-for-muse
sudo install -d -o root -g garmin-for-muse -m 0750 /etc/garmin-for-muse
sudo install -d -o garmin-for-muse -g garmin-for-muse -m 0700 /var/lib/garmin-for-muse
```

| Path | Owner / Group | Mode | Purpose |
| --- | --- | --- | --- |
| `/opt/garmin-for-muse` | `root:root` | `0755` | Application source and virtual environment (`.venv`) |
| `/etc/garmin-for-muse` | `root:garmin-for-muse` | `0750` | Environment file, API key, and optional TLS files |
| `/var/lib/garmin-for-muse` | `garmin-for-muse:garmin-for-muse` | `0700` | SQLite DB, `garmin_tokens.json`, and `audit.jsonl` |

## 4. Installation in an Isolated Virtual Environment

Copy the repository into `/opt/garmin-for-muse`, create the virtual environment, and install the package:

```bash
sudo cp -r . /opt/garmin-for-muse/app
sudo python3.12 -m venv /opt/garmin-for-muse/.venv
sudo /opt/garmin-for-muse/.venv/bin/pip install --upgrade pip
sudo /opt/garmin-for-muse/.venv/bin/pip install /opt/garmin-for-muse/app
```

Verify the installed CLI entrypoints:

```bash
ls -1 /opt/garmin-for-muse/.venv/bin/garmin-for-muse*
# Expected:
# /opt/garmin-for-muse/.venv/bin/garmin-for-muse
# /opt/garmin-for-muse/.venv/bin/garmin-for-muse-auth
# /opt/garmin-for-muse/.venv/bin/garmin-for-muse-sync
```

## 5. Configuration

### 5.1 Generate the API Key

Generate a 64-hex-character key (exceeds the 32-character fail-closed minimum):

```bash
sudo sh -c 'umask 027; openssl rand -hex 32 > /etc/garmin-for-muse/api_key'
sudo chown root:garmin-for-muse /etc/garmin-for-muse/api_key
sudo chmod 0640 /etc/garmin-for-muse/api_key
```

### 5.2 Create `/etc/garmin-for-muse/garmin-for-muse.env`

Create the environment file with restrictive permissions (`0640`, `root:garmin-for-muse`):

```bash
sudo tee /etc/garmin-for-muse/garmin-for-muse.env > /dev/null <<'EOF'
GARMIN_HOST=127.0.0.1
GARMIN_PORT=8421
GARMIN_ALLOW_LOOPBACK=true
GARMIN_API_KEY_FILE=/etc/garmin-for-muse/api_key
GARMIN_STATE_DIR=/var/lib/garmin-for-muse
GARMIN_TIMEZONE=UTC
# Keep GARMIN_READ_ONLY commented out here if you plan to toggle temporary
# write windows with a systemd drop-in Environment=GARMIN_READ_ONLY=false.
# See the systemd.exec(5) precedence note below.
# GARMIN_READ_ONLY=true
EOF
sudo chown root:garmin-for-muse /etc/garmin-for-muse/garmin-for-muse.env
sudo chmod 0640 /etc/garmin-for-muse/garmin-for-muse.env
```

> **`GARMIN_TIMEZONE`**: defaults to `UTC`. Set it to your preferred IANA timezone (for example `America/New_York` or `Asia/Tokyo`) so "today" in `/v1/health/daily` and horizon checks in `/v1/workouts*` match your local calendar date.

> **`systemd.exec(5)` precedence note**: `EnvironmentFile=` **always overrides** `Environment=`, regardless of line order, including drop-ins (`*.service.d/*.conf`). Leave `GARMIN_READ_ONLY` commented out in `/etc/garmin-for-muse/garmin-for-muse.env` so the unit's `Environment=GARMIN_READ_ONLY=true` enforces the safe default while still letting a drop-in override it cleanly (or use a drop-in `EnvironmentFile=` that supersedes the base file).

## 6. Interactive Garmin Connect Token Bootstrap

Run the interactive OAuth login (supports MFA; the password is never written to disk) as the `garmin-for-muse` user:

```bash
sudo -u garmin-for-muse \
  env GARMIN_STATE_DIR=/var/lib/garmin-for-muse \
  /opt/garmin-for-muse/.venv/bin/garmin-for-muse-auth login
```

Verify token status locally (zero network calls) and confirm strict file permissions:

```bash
sudo -u garmin-for-muse \
  env GARMIN_STATE_DIR=/var/lib/garmin-for-muse \
  /opt/garmin-for-muse/.venv/bin/garmin-for-muse-auth status

sudo stat -c "%a %U:%G %n" /var/lib/garmin-for-muse/garmin_tokens.json
# Expected: 600 garmin-for-muse:garmin-for-muse /var/lib/garmin-for-muse/garmin_tokens.json
```

## 7. Install and Start the Hardened `systemd` Service

Install the service unit and `logrotate` configuration:

```bash
sudo install -o root -g root -m 0644 \
  /opt/garmin-for-muse/app/packaging/systemd/garmin-for-muse.service \
  /etc/systemd/system/garmin-for-muse.service

sudo install -o root -g root -m 0644 \
  /opt/garmin-for-muse/app/packaging/logrotate/garmin-for-muse.logrotate.tmpl \
  /etc/logrotate.d/garmin-for-muse

sudo systemctl daemon-reload
sudo systemctl enable --now garmin-for-muse.service
sudo systemctl status garmin-for-muse.service
```

## 8. Smoke Checks

Run these checks locally on the VM:

```bash
API_KEY="$(sudo cat /etc/garmin-for-muse/api_key)"

# 1. Unauthorized request must return 401
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8421/health
# Expected: 401

# 2. Authorized /health check (zero Garmin calls)
curl -sS -H "Authorization: Bearer ${API_KEY}" http://127.0.0.1:8421/health

# 3. Read endpoint check (all sports)
curl -sS -H "Authorization: Bearer ${API_KEY}" "http://127.0.0.1:8421/v1/activities/recent?limit=5"

# 4. Write dry-run check (zero Garmin mutation calls; allowed in read-only mode)
curl -sS -X POST \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -H "X-Dry-Run: true" \
  -d '{"name":"Easy run","sport":"running","steps":[{"step_type":"warmup","duration_seconds":600,"target":{"type":"no_target"}}]}' \
  http://127.0.0.1:8421/v1/workouts

# 5. Real write must be blocked with 403 read_only_mode
curl -sS -o /dev/null -w "%{http_code}\n" -X POST \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: smoke-check-key-001" \
  -d '{"name":"Easy run","sport":"running","steps":[{"step_type":"warmup","duration_seconds":600,"target":{"type":"no_target"}}]}' \
  http://127.0.0.1:8421/v1/workouts
# Expected: 403
```

## 9. Muse Integration

Configure Muse to call the local bridge:

- **Base URL**: `http://127.0.0.1:8421`
- **Authentication header**: `Authorization: Bearer <API_KEY>` loaded from Muse's secret store (never hardcoded in prompts or config files committed to Git).
- **Recommended initial mode**: operate in **read-only mode** first (`GARMIN_READ_ONLY=true`) and verify daily health, activity reads, and `dry_run` workout payloads.

### Controlled Write Enablement

When you are ready to allow running workout mutations (`/v1/workouts*`), create a temporary `systemd` drop-in (requires `GARMIN_READ_ONLY` to be omitted/commented in `/etc/garmin-for-muse/garmin-for-muse.env`):

```bash
sudo install -d -o root -g root -m 0755 /etc/systemd/system/garmin-for-muse.service.d
sudo tee /etc/systemd/system/garmin-for-muse.service.d/write-mode.conf > /dev/null <<'EOF'
[Service]
Environment=GARMIN_READ_ONLY=false
EOF
sudo systemctl daemon-reload
sudo systemctl restart garmin-for-muse.service
```

To return to read-only mode immediately:

```bash
sudo rm -f /etc/systemd/system/garmin-for-muse.service.d/write-mode.conf
sudo systemctl daemon-reload
sudo systemctl restart garmin-for-muse.service
```

If you prefer keeping `GARMIN_READ_ONLY=true` inside `/etc/garmin-for-muse/garmin-for-muse.env`, override it with a second `EnvironmentFile=/etc/garmin-for-muse/write-override.env` in the drop-in instead of `Environment=`.

## 10. Optional Background Sync Timers (Disabled by Default)

Example `systemd` units for periodic morning health sync and recent activity sync are provided in `packaging/systemd/examples/`. They are **optional and disabled by default** so a fresh install makes zero automatic background calls to Garmin Connect.

Before enabling either timer:

1. Edit the `OnCalendar=` lines in the `.timer` file to replace `UTC` with your local IANA timezone and preferred schedule.
2. Copy the desired `.service` and `.timer` files to `/etc/systemd/system/`.
3. Run `sudo systemctl daemon-reload` and `sudo systemctl enable --now <timer-name>.timer`.

## 11. Optional Dedicated Loopback Health Probe

The optional loopback health probe (`GARMIN_LOOPBACK_HEALTH_ENABLED`) is **disabled by default**. It exposes strictly `GET /health` and `HEAD /health` with a minimal JSON payload (`status`, `version`, `read_only`, `storage_ok`), zero `/v1/*` routes, and zero Garmin calls.

When the primary API already binds `127.0.0.1:8421`, you **must** assign a distinct port for the health probe (startup fails closed on port collision):

```ini
GARMIN_LOOPBACK_HEALTH_ENABLED=true
GARMIN_LOOPBACK_HEALTH_HOST=127.0.0.1
GARMIN_LOOPBACK_HEALTH_PORT=8422
```

## 12. Optional Secondary Profile: Remote VPS over a Private Mesh

If Muse runs on a different machine than `garmin-for-muse`, bind the bridge strictly to your private mesh interface (for example Tailscale within the RFC 6598 Shared Address Space `/10` CGNAT range or `fd7a:115c:a1e0::/48`) and enable fail-closed HTTPS:

1. Provision a TLS certificate and key readable only by the service group:
   - `/etc/garmin-for-muse/tls.crt` (`root:garmin-for-muse`, `0640`)
   - `/etc/garmin-for-muse/tls.key` (`root:garmin-for-muse`, `0440`)
2. Update `/etc/garmin-for-muse/garmin-for-muse.env`:

```ini
GARMIN_HOST=198.51.100.10  # Replace with your actual private mesh IP (RFC 6598 CGNAT /10 or fd7a:115c:a1e0::/48)
GARMIN_PORT=8421
GARMIN_ALLOW_LOOPBACK=false
GARMIN_TLS_CERT_FILE=/etc/garmin-for-muse/tls.crt
GARMIN_TLS_KEY_FILE=/etc/garmin-for-muse/tls.key
```

3. Add a `systemd` drop-in so the service waits for your mesh daemon (example for Tailscale):

```bash
sudo install -d -o root -g root -m 0755 /etc/systemd/system/garmin-for-muse.service.d
sudo tee /etc/systemd/system/garmin-for-muse.service.d/mesh.conf > /dev/null <<'EOF'
[Unit]
After=tailscaled.service
Wants=tailscaled.service
EOF
sudo systemctl daemon-reload
sudo systemctl restart garmin-for-muse.service
```

4. On this remote mesh profile, the primary API is no longer bound to `127.0.0.1`, so an optional local loopback health probe may safely use `127.0.0.1:8421` if needed.

## 13. Maintenance and Troubleshooting

- **Circuit breaker `OPEN_AUTH_REQUIRED` (`503 garmin_auth_required`)**: the breaker never auto-closes after a persistent `401`. Re-run `garmin-for-muse-auth login` as `garmin-for-muse`, verify `status`, and restart the service if needed.
- **Rate limits (`429 garmin_rate_limited`)**: wait for the cooldown window (`Retry-After` or persistent exponential backoff). Avoid disabling the breaker or retrying in tight loops.
- **Service logs**:

```bash
sudo journalctl -u garmin-for-muse.service -n 100 --no-pager
```

- **Audit log**:

```bash
sudo tail -n 20 /var/lib/garmin-for-muse/audit.jsonl
```

- **Backup hygiene**: back up configuration selectively and never commit `/etc/garmin-for-muse/` or `/var/lib/garmin-for-muse/` to Git. Note that `garmin_tokens.json` grants access to your Garmin Connect account and must always stay `0600`.
