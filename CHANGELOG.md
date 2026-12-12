# Changelog

## v2.1.0
- Python port of the Bash policy v1.1.0 with identical log lines.
- Size (MB) and retention (days) limits per index; whichever is reached first triggers deletion, oldest first, until both are met.
- Bounded memory via `--max-batch-files`; no O(N²) rescans.
- `--dry-run`, `--stdout`, `--version`; `days=` key (`retention=` accepted as alias).
- New log actions: `config_line_ignored`, `dry_run_deleting_file`.
- systemd service + 24h timer installer (`Nice=10`, no start/runtime timeout).
- Test suites: scenario tests and differential fuzzing against the Bash algorithm.
