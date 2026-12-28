# Security Policy

## Supported Versions

This repository is a public showcase maintained on a best-effort basis with minimal support.

| Version | Supported |
| --- | --- |
| `0.1.x` | Best-effort security fixes |
| `< 0.1.0` | Not supported |

## Reporting a Vulnerability

If you discover a security vulnerability in `garmin-for-muse`, please report it privately through GitHub Security Advisories:

- <https://github.com/Homeboyz-IT/garmin-for-muse/security/advisories/new>

Please **do not** open a public issue, pull request, or discussion for an undisclosed vulnerability.

When submitting a report, please include:

- A clear description of the issue and its potential impact.
- Affected version, configuration, or endpoint.
- Minimal reproduction steps (using synthetic data only — never include real Garmin tokens, credentials, or private network details).
- Any suggested remediation, if available.

## Minimal Support and No SLA

`garmin-for-muse` is provided as-is under the [MIT License](LICENSE). Maintenance is strictly best-effort:

- There is no guaranteed response time or SLA.
- There is no bug bounty program.
- Security fixes, when accepted, are released on a best-effort schedule.

## Deployment Security Baseline

When running `garmin-for-muse` against a real Garmin Connect account:

- **Keep read-only mode enabled by default**: leave `GARMIN_READ_ONLY=true` unless you explicitly enable a controlled write session.
- **Restrict network exposure**: bind to loopback (`127.0.0.1` or `::1`, default) or to a private mesh interface only (for example within the RFC 6598 Shared Address Space `/10` CGNAT range or `fd7a:115c:a1e0::/48`). Never bind to `0.0.0.0`, `::`, or a public Internet address.
- **Require strong authentication**: generate a random API key of at least 32 characters (for example via `openssl rand -hex 32`) and keep `Authorization: Bearer` fail-closed.
- **Protect secrets and tokens on disk**: store environment files, API keys, TLS private keys, and `garmin_tokens.json` with restrictive permissions (`0600` or `0400`, or `0640`/`0440` when read by a dedicated unprivileged service group). Never commit `.env` files, tokens, SQLite databases, audit logs, or certificates to Git.
- **Optional TLS**: if you expose the service over a private mesh rather than local loopback, enable fail-closed TLS (`GARMIN_TLS_CERT_FILE` and `GARMIN_TLS_KEY_FILE`).
- **Unofficial API risk**: this project relies on the unofficial Garmin Connect library `garminconnect==0.3.22` (without `garth`). It is not affiliated with or endorsed by Garmin Ltd. Unofficial API endpoints may change or rate-limit accounts without notice; keep the persistent circuit breaker enabled and avoid aggressive polling.
