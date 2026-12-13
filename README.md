# Splunk Frozen Retention Policy — Python v2.1.0

Python port of the Bash `Splunk_Frozen_Retention_Policy.sh` v1.1.0.
Same behaviour and **same log lines** (all actions/fields kept), lighter on resources.

| File | Purpose |
| --- | --- |
| `splunk_frozen_retention_policy.py` | Main policy (size MB + retention days + empty-dir cleanup) |
| `index_size.conf` | Per-index limits: `index=<name>,size=<MB>,days=<days>` |
| `Splunk_Frozen_Policy_service.sh` | systemd oneshot + 24h timer (Nice=10, IO idle) |
| `tests/test_splunk_frozen_retention_policy.py` | All TEST.sh scenarios (F1..F25) + failure paths |
| `tests/test_challenging.py` | Differential fuzzing vs. the Bash algorithm, bounded memory, races, odd inputs |

## Requirements

Linux, Python 3 (standard library only, no pip packages), root (or a user that can delete under the frozen path),
systemd for the optional timer.

## Install

```bash
mkdir -p /root/scripts
cp splunk_frozen_retention_policy.py index_size.conf Splunk_Frozen_Policy_service.sh /root/scripts/
# edit /root/scripts/index_size.conf, then test without deleting anything:
python3 /root/scripts/splunk_frozen_retention_policy.py --dry-run --stdout
# install the systemd service + 24h timer:
bash /root/scripts/Splunk_Frozen_Policy_service.sh
systemctl status Splunk_Frozen_Policy.timer
```
Override defaults with `SCRIPT_PATH` / `PYTHON_BIN` env vars when running the installer.

## Config

```
index=index1,size=100,days=7
```

| Key | Unit | Meaning |
| --- | --- | --- |
| `index` | name | Directory name directly under the frozen path |
| `size` | **MB (MiB)** | Max size of the index. 1 MB here = 1,048,576 bytes (1024 x 1024), same as `du -m`. Measured as **disk usage** (allocated blocks), not apparent file size. Example: `size=100` = 100 MiB (about 104.86 million bytes). |
| `days` | days | Max age of a file, from its modification time (mtime) |

`retention=` is still accepted as an alias of `days=`. Invalid lines are skipped and logged as
`action="config_line_ignored"`.

## Run

```bash
python3 /root/scripts/splunk_frozen_retention_policy.py            # real run
python3 /root/scripts/splunk_frozen_retention_policy.py --dry-run  # only log what would be deleted
```
Options / env vars: `--frozen-path` (`FROZEN_PATH`), `--config` (`CONFIG_FILE`),
`--log-file` (`LOG_FILE`), `--lock-file` (`LOCK_FILE`),
`--max-batch-files` (`MAX_BATCH_FILES`, default 200000 ≈ 80 MB RAM), `--stdout`.

## Log actions

`exceeds_limit`, `deleting_file`, `deletion_summary`, `final_summary`, `skipped_unconfigured`,
`deleted_empty_dir`, `empty_folder_cleanup_done`, `skipped_locked`, `delete_failed`,
`delete_loop_stop`, `error` — identical format to v1.1.0.
New: `config_line_ignored`, `dry_run_deleting_file` (only with `--dry-run`).

### Limits: whichever is reached first, no priority

Deletion starts when **either** `size` or `days` is exceeded and continues (oldest first) until
**both** are satisfied. Each `deleting_file` line lists every rule the file breaks:

```
...,reason=size_limit_exceeded,overage_mb=12,message=...                                   # size only
...,reason=retention_days_exceeded,overage_days=10,message=...                              # days only
...,reason=size_limit_exceeded|retention_days_exceeded,overage_mb=12,overage_days=20,message=...  # both
```
(v1.1.0 Bash wrote only `size_limit_exceeded` in the "both" case. If a Splunk search filters on
`reason="size_limit_exceeded"` exactly, use `reason="*size_limit_exceeded*"` instead.)

## Why it is cheaper than the Bash version

* Bash re-ran `du` + 3× `find | sort` over the whole index **after every deleted file** (O(N²)).
* Python: an index inside its limits is walked **once**; retention-only cleanup **once**;
  size cleanup **at most twice**. Sizes are tracked incrementally while deleting.
* Memory is capped by `--max-batch-files`: an hourly histogram from the first walk says exactly
  what must go; a huge backlog is deleted in strictly oldest-first batches instead of loading
  millions of paths. Batching never changes the result (verified by fuzzing).
* Benchmark, 1,000,000 files on ext4 (811,260 deleted): budget 100k → 59 MB RSS / 58 s;
  unbounded → 228 MB / 48 s; identical deletions.
* Empty-dir cleanup only visits dirs that were empty or held a deleted file (no extra full walk).
* One directory handle open at a time; no subprocesses.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
