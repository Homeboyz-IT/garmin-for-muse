# Contributing to `garmin-for-muse`

Thank you for your interest in `garmin-for-muse`. Please read the guidelines below before opening an issue or pull request.

## Minimal Support Policy

This repository is a public showcase provided as-is under the [MIT License](LICENSE). Maintenance is best-effort with no SLA or guaranteed turnaround time.

Before starting work on a large change, please open an issue describing the proposal so maintainers can confirm whether it fits the project scope.

## v0.1 Scope Boundaries

Contributions to the `0.1.x` line should respect the validated design boundaries:

- **All-sports reads**: read endpoints return health metrics, activities, training status, personal records, scheduled workouts, and library workouts across all sports.
- **Running-only writes**: write endpoints under `/v1/workouts*` only accept `sport: "running"`; other sports must continue returning `422 sport_not_supported`.
- **Safe defaults**: `GARMIN_READ_ONLY=true` by default, fail-closed Bearer authentication, `dry_run` support, persistent SQLite circuit breaker, and single-flight token refresh.
- **Single-process architecture**: keep the server single-process (`uvicorn` with `workers=1`).
- **Pinned dependency**: keep `garminconnect==0.3.22` pinned without `garth`.
- **VM Muse first**: local loopback (`127.0.0.1:8421` with `GARMIN_ALLOW_LOOPBACK=true`) is the primary deployment target; private mesh setups remain optional secondary profiles.

## Language and Git Conventions

- Write all code, comments, docstrings, documentation, tests, issues, and pull requests in **English**.
- Follow [Conventional Commits](https://www.conventionalcommits.org/) for commit messages and PR titles (for example `feat(api): add activity filter`, `fix(auth): handle token expiry`, `docs(setup): clarify loopback probe`, `test(writes): verify running guard`).

## Testing and Quality Bar

All pull requests must pass CI checks with zero outbound network access:

```bash
ruff check src tests
pytest -v
```

- Tests must be **100% offline and mocked**.
- Never call live Garmin Connect endpoints in automated tests or CI.
- Add or update focused unit tests for every behavioral change.

## Privacy and Secret Hygiene

Never include any of the following in code, tests, docs, issues, or pull requests:

- Secrets, API keys, Bearer tokens, OAuth tokens, passwords, or private keys.
- Personal names, email addresses, or Garmin account data.
- Real private or public IP addresses, internal hostnames, or provider-specific private mesh DNS suffixes. Use RFC 2606 domains (such as `example.com`) and RFC 5737 documentation IP ranges (such as `198.51.100.x`), or loopback (`127.0.0.1`, `::1`) and RFC 6598 Shared Address Space (`/10` CGNAT) / IPv6 ULA (`fd7a:115c:a1e0::/48`) references without literal CGNAT IPv4 addresses when describing private mesh topologies.

## License

By submitting a contribution to `garmin-for-muse`, you agree that your contribution is licensed under the repository's [MIT License](LICENSE).
