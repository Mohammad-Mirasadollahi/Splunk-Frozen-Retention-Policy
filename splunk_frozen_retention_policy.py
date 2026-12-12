#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Splunk Frozen Retention Policy (Python port) v2.1.0

Enforces, per index directory under FROZEN_PATH:
  * a maximum frozen size in MB              (index_size.conf: size=)
  * a maximum file age in days (mtime vs now) (index_size.conf: days=)
Oldest files are deleted first until both limits are satisfied, then empty
non-index directories are removed. Indexes missing from the config are never
modified (only a `skipped_unconfigured` log line is written).

Log lines are identical (same actions / fields) to the original Bash script
v1.1.0, so existing Splunk searches and dashboards keep working.

Designed for petabyte-scale trees:
  * os.scandir based, iterative walk (no recursion, one directory fd open).
  * An index within its limits is walked exactly ONCE; retention-only cleanup
    is done in that same single walk; size cleanup needs one more walk.
    (The Bash version re-ran `du` + 3x `find | sort` after every single
    deleted file, i.e. O(N^2).)
  * Memory is BOUNDED: at most --max-batch-files file entries are held at a
    time. A per-hour histogram built during the first walk tells exactly
    which files must go; if that is more than the budget (e.g. a first run on
    a huge backlog) the deletion is done in strictly oldest-first batches,
    one extra walk per batch, instead of loading millions of paths into RAM.
  * Disk usage is measured like `du` (st_blocks * 512), sizes are tracked
    incrementally while deleting instead of being re-measured.

Python 3.6+ standard library only. Linux is the target platform; it also runs
on Windows/macOS (used by the test-suite).
"""

import argparse
import heapq
import os
import secrets
import stat as stat_mod
import sys
import time
from datetime import datetime

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows
    fcntl = None
    import msvcrt  # type: ignore

VERSION = "2.1.0"

MIB = 1024 * 1024
DAY = 86400
HOUR = 3600
NS = 1000000000
INF = float("inf")

DEFAULT_FROZEN_PATH = "/frozen"
DEFAULT_LOG_FILE = "/var/log/Splunk_Frozen_Data.log"
DEFAULT_CONFIG_FILE = "/root/scripts/index_size.conf"
DEFAULT_LOCK_FILE = "/var/lock/Splunk_Frozen_Retention_Policy.lock"
# Measured ~400 bytes of RAM per held entry (Python 3.14, Linux):
# 200k entries -> ~80 MB peak. Benchmark (1M files): 100k budget = 59 MB RSS,
# unbounded = 228 MB, same result and about the same run time.
DEFAULT_MAX_BATCH_FILES = 200000

# kinds yielded by iter_tree
KIND_FILE = 0
KIND_DIR = 1
KIND_EMPTY_DIR = 2


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
_ts_cache = [None, ""]


def now_ts():
    """Local timestamp, same as `date +%Y-%m-%dT%H:%M:%S%z` (cached per second)."""
    t = int(time.time())
    if _ts_cache[0] != t:
        _ts_cache[1] = datetime.fromtimestamp(t).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
        _ts_cache[0] = t
    return _ts_cache[1]


def new_process_id():
    """6 upper-case hex chars, same as `openssl rand -hex 3 | tr a-f A-F`."""
    return secrets.token_hex(3).upper()


def disk_bytes(st):
    """Allocated size like `du` (st_blocks*512); falls back to st_size."""
    blocks = getattr(st, "st_blocks", None)
    if blocks is None:
        return st.st_size
    return blocks * 512


def ceil_mb(nbytes):
    """Bytes -> MB rounded up (what `du -m` reports)."""
    if nbytes <= 0:
        return 0
    return -(-nbytes // MIB)


def ceil_kb(nbytes):
    if nbytes <= 0:
        return 0
    return -(-nbytes // 1024)


def kb_to_mb_str(kb):
    return "%.2f" % (kb / 1024.0)


def trunc_days(seconds):
    """Integer days truncated toward zero (bash `$(( x / 86400 ))`)."""
    if seconds >= 0:
        return seconds // DAY
    return -((-seconds) // DAY)


def ns_to_s(ns):
    """Integer mtime seconds, truncated like `stat -c %Y` / `${T@%.*}`."""
    return ns // NS if ns >= 0 else -((-ns) // NS)


def epoch_s(st):
    return ns_to_s(st.st_mtime_ns)


def local_date(sec):
    return datetime.fromtimestamp(sec).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
class Logger(object):
    """Append-only, line-buffered key="value" logger."""

    def __init__(self, path, echo=False):
        self.path = path
        self.echo = echo
        self._fh = None

    def open(self):
        d = os.path.dirname(self.path)
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except OSError:
                pass
        self._fh = open(self.path, "a", buffering=1, encoding="utf-8",
                        errors="backslashreplace", newline="\n")
        return self

    def line(self, text):
        if self._fh is None:
            self.open()
        self._fh.write(text + "\n")
        if self.echo:
            sys.stdout.write(text + "\n")

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# --------------------------------------------------------------------------- #
# Single instance lock
# --------------------------------------------------------------------------- #
class InstanceLock(object):
    def __init__(self, path):
        self.path = path
        self._fh = None

    def acquire(self):
        d = os.path.dirname(self.path)
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except OSError:
                pass
        fh = open(self.path, "a+")
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self):
        if self._fh is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._fh.close()
        self._fh = None


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def _is_uint(s):
    """Only ASCII digits, like bash `^[0-9]+$`."""
    return bool(s) and all("0" <= c <= "9" for c in s)


def parse_config(path, on_invalid=None):
    """
    Parse index_size.conf.

    Line format:  index=<name>,size=<MB>,days=<days>
    ('retention=' is still accepted as an alias of 'days=' for old configs.)
    Blank lines and '#' comments are ignored; spaces around keys/values, any
    key order, upper-case keys, CRLF line endings and a UTF-8 BOM (Windows
    editors) are tolerated. Invalid lines are skipped (reported via
    on_invalid(lineno, line)). If an index is listed twice the last line wins.

    Returns {index: (size_mb, days)}.
    """
    limits = {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\n").rstrip("\r")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            fields = {}
            for part in line.split(","):
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                fields["".join(k.split()).lower()] = "".join(v.split())
            index = fields.get("index", "")
            size = fields.get("size", "")
            days = fields.get("days", fields.get("retention", ""))
            if not index or not _is_uint(size) or not _is_uint(days) \
                    or "/" in index or "\\" in index or index in (".", ".."):
                if on_invalid is not None:
                    on_invalid(lineno, line)
                continue
            limits[index] = (int(size), int(days))
    return limits


# --------------------------------------------------------------------------- #
# Filesystem walk
# --------------------------------------------------------------------------- #
def iter_tree(root):
    """
    Iterative scandir walk that does not follow symlinks below `root`.

    Yields (kind, path, stat) for the root dir, every sub-directory and every
    regular file, plus (KIND_EMPTY_DIR, path, None) for every directory that
    has no entries at all. Unreadable entries are skipped (like `2>/dev/null`).
    Only one directory handle is open at any time.
    """
    try:
        root_st = os.stat(root)
    except OSError:
        return
    yield KIND_DIR, root, root_st
    stack = [root]
    while stack:
        d = stack.pop()
        empty = True
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for entry in it:
                empty = False
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield KIND_DIR, entry.path, entry.stat(follow_symlinks=False)
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        yield KIND_FILE, entry.path, entry.stat(follow_symlinks=False)
                except OSError:
                    continue
        if empty:
            yield KIND_EMPTY_DIR, d, None


class _RevStr(object):
    """String wrapper with inverted ordering (for max-heap tie breaks)."""
    __slots__ = ("s",)

    def __init__(self, s):
        self.s = s

    def __lt__(self, other):
        return self.s > other.s

    def __eq__(self, other):
        return self.s == other.s


def plan_deletions(expired, candidates, need_bytes):
    """
    Choose which files to delete, oldest first.

    expired     list of (mtime_ns, path, bytes, mtime_s) that are over the
                retention limit; they are always deleted.
    candidates  iterable of (mtime_ns, path, bytes, mtime_s) for all other
                files (any order, streamed).
    need_bytes  bytes that must be freed to get within the size limit
                (<= 0 when the size limit is already met).

    Returns (selected, oldest_kept_ns) where `selected` is sorted oldest
    first and is the shortest oldest-first prefix of all files that frees
    `need_bytes` and contains every expired file; `oldest_kept_ns` is the
    mtime_ns of the oldest file NOT selected (None if every candidate is
    selected or there were none).

    Memory is O(len(selected)): a max-heap holds the currently-needed oldest
    files; newer ones are evicted as soon as older files cover the need.
    """
    expired = sorted(expired)  # tuples sort by (mtime_ns, path): paths are unique
    rem = need_bytes - sum(t[2] for t in expired)
    oldest_kept = None
    heap = []
    heap_bytes = 0
    for item in candidates:
        if rem <= 0:
            # nothing needed from candidates: just track the oldest kept one
            if oldest_kept is None or item[0] < oldest_kept:
                oldest_kept = item[0]
            continue
        heapq.heappush(heap, (-item[0], _RevStr(item[1]), item))
        heap_bytes += item[2]
        while heap and heap_bytes - heap[0][2][2] >= rem:
            popped = heapq.heappop(heap)[2]
            heap_bytes -= popped[2]
            if oldest_kept is None or popped[0] < oldest_kept:
                oldest_kept = popped[0]
    chosen = sorted(h[2] for h in heap)
    return expired + chosen, oldest_kept


def plan_hour_batches(hist, need_bytes, cutoff_s, budget):
    """
    Use the per-hour histogram {hour: [count, bytes, min_s]} of an index to
    find what must be deleted, without holding any path in memory.

    Every hour < `boundary` is deleted completely; inside the `boundary` hour
    an exact oldest-first selection is still needed (plan_deletions); hours
    after it are kept. Returns (groups, boundary, rem_in_boundary, after_s):
      groups           list of lists of consecutive hour keys, each group
                       holding at most `budget` files (or one single hour)
      boundary         the partially-deleted hour (INF = delete everything)
      rem_in_boundary  bytes still needed from the boundary hour
      after_s          min mtime_s of the first hour after the boundary
    """
    keys = sorted(hist)
    boundary = None
    if need_bytes > 0:
        cum = 0
        for k in keys:
            if cum + hist[k][1] >= need_bytes:
                boundary = k
                break
            cum += hist[k][1]
        else:
            boundary = INF
    cut_key = cutoff_s // HOUR
    if keys and keys[0] <= cut_key and hist[keys[0]][2] <= cutoff_s:
        boundary = cut_key if boundary is None else max(boundary, cut_key)
    if boundary is None:
        return [], None, 0, None

    before = 0
    after_s = None
    groups, cur, cnt = [], [], 0
    for k in keys:
        if k > boundary:
            after_s = hist[k][2]
            break
        if k < boundary:
            before += hist[k][1]
        c = hist[k][0]
        if cur and cnt + c > budget:
            groups.append(cur)
            cur, cnt = [], 0
        cur.append(k)
        cnt += c
    if cur:
        groups.append(cur)
    return groups, boundary, need_bytes - before, after_s


class _DeleteState(object):
    __slots__ = ("total", "count", "deleted_kb")

    def __init__(self, total, count):
        self.total = total
        self.count = count
        self.deleted_kb = 0

    def exceeds(self, oldest_s, limit_bytes, retention_days):
        if self.total > limit_bytes:
            return True
        return (self.count > 0 and oldest_s is not None
                and trunc_days(int(time.time()) - oldest_s) > retention_days)


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #
class RetentionPolicy(object):
    def __init__(self, frozen_path, limits, log, dry_run=False,
                 max_batch_files=DEFAULT_MAX_BATCH_FILES):
        self.frozen_path = frozen_path
        self.limits = limits
        self.log = log
        self.dry_run = dry_run
        self.max_batch_files = max(1, int(max_batch_files))
        self.index_roots = set()
        self.cleanup_candidates = set()
        self.walks = {}       # index -> number of tree walks (used by tests)
        self.peak_held = 0    # max file entries held at once (used by tests)

    # -- discovery ---------------------------------------------------------
    def index_dirs(self):
        """Index directories directly below FROZEN_PATH, sorted (like a glob)."""
        out = []
        with os.scandir(self.frozen_path) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():  # follows a symlinked index root, like */
                        out.append((entry.name, entry.path))
                except OSError:
                    continue
        out.sort()
        return out

    def _walk(self, name, path):
        self.walks[name] = self.walks.get(name, 0) + 1
        return iter_tree(path)

    def _held(self, n):
        if n > self.peak_held:
            self.peak_held = n

    # -- main --------------------------------------------------------------
    def run(self):
        dirs = self.index_dirs()
        self.index_roots = set(p for _, p in dirs)
        for name, path in dirs:
            pid = new_process_id()
            try:
                if name not in self.limits:
                    self.skip_unconfigured(pid, name, path)
                else:
                    size_mb, days = self.limits[name]
                    self.process_index(pid, name, path, size_mb, days)
            except Exception as exc:  # keep going with the other indexes
                self.log.line(
                    'timestamp="%s",process_id="%s",frozen_index="%s",action="error",'
                    'message="Unexpected error while processing index: %s"'
                    % (now_ts(), pid, name, str(exc).replace('"', "'")))
        self.cleanup_empty_folders()
        self.log.line(
            'timestamp="%s",action="empty_folder_cleanup_done",'
            'message="Empty non-index directories cleaned"' % now_ts())

    def skip_unconfigured(self, pid, name, path):
        total = 0
        for kind, p, st in self._walk(name, path):
            if kind == KIND_EMPTY_DIR:
                self.cleanup_candidates.add(p)
            else:
                total += disk_bytes(st)
        self.log.line(
            'timestamp="%s",process_id="%s",frozen_index="%s",action="skipped_unconfigured",'
            'final_frozen_size_mb="%d",message="Index not defined in config; left unchanged"'
            % (now_ts(), pid, name, ceil_mb(total)))

    def process_index(self, pid, name, path, size_limit_mb, retention_days):
        log = self.log
        now = int(time.time())
        limit_bytes = size_limit_mb * MIB
        budget = self.max_batch_files
        # age_days = trunc((now - mtime)/86400) > R  <=>  mtime <= now-(R+1)*86400
        cutoff = now - (retention_days + 1) * DAY

        # ---- pass 1: metrics, hour histogram, expired files (bounded) -----
        total = 0
        count = 0
        oldest_s = newest_s = None
        oldest_live_s = None      # oldest file NOT over retention
        hist = {}                 # hour -> [count, bytes, min_s]
        expired = []
        expired_bytes = 0
        expired_fits = True
        for kind, p, st in self._walk(name, path):
            if kind == KIND_EMPTY_DIR:
                self.cleanup_candidates.add(p)
                continue
            b = disk_bytes(st)
            total += b
            if kind != KIND_FILE:
                continue
            count += 1
            ns = st.st_mtime_ns
            s = ns_to_s(ns)
            if oldest_s is None or s < oldest_s:
                oldest_s = s
            if newest_s is None or s > newest_s:
                newest_s = s
            h = s // HOUR
            e = hist.get(h)
            if e is None:
                hist[h] = [1, b, s]
            else:
                e[0] += 1
                e[1] += b
                if s < e[2]:
                    e[2] = s
            if s <= cutoff:
                expired_bytes += b
                if expired_fits:
                    if len(expired) < budget:
                        expired.append((ns, p, b, s))
                    else:
                        expired_fits = False
                        expired = []
            elif oldest_live_s is None or s < oldest_live_s:
                oldest_live_s = s
        self._held(len(expired))

        frozen_mb = ceil_mb(total)
        oldest_age = trunc_days(now - oldest_s) if count else 0
        size_over = total > limit_bytes          # == frozen_mb > size_limit_mb
        ret_over = count > 0 and oldest_age > retention_days

        if size_over or ret_over:
            start = time.time()
            reasons, overages = [], []
            if size_over:
                reasons.append("size_limit_exceeded")
                overages.append("overage_mb=%d" % (frozen_mb - size_limit_mb))
            if ret_over:
                reasons.append("retention_days_exceeded")
                overages.append("overage_days=%d" % (oldest_age - retention_days))
            log.line(
                'timestamp="%s",process_id="%s",frozen_index="%s",action="exceeds_limit",'
                'reason="%s",%s,exceeds_limit_frozen_size_mb="%d",frozen_size_limit_mb="%d",'
                'current_frozen_days_with_logs="%d",frozen_retention_days="%d",'
                'message="Index exceeds defined limits"'
                % (now_ts(), pid, name, " | ".join(reasons), ",".join(overages),
                   frozen_mb, size_limit_mb, oldest_age, retention_days))

            need = total - limit_bytes
            if expired_fits and need <= expired_bytes:
                # fast path: retention alone fixes everything -> no 2nd walk
                expired.sort()
                batches = iter([(expired, oldest_live_s)])
            else:
                expired = None
                batches = self._batches(name, path, hist, need, cutoff, budget)

            ds = _DeleteState(total, count)
            remaining_oldest = oldest_s
            for selected, after_s in batches:
                status, remaining_oldest = self._delete_batch(
                    pid, name, selected, after_s, ds,
                    limit_bytes, size_limit_mb, retention_days)
                selected = None
                if status != "continue":
                    break
            else:
                if ds.exceeds(remaining_oldest, limit_bytes, retention_days):
                    log.line(
                        'timestamp="%s",process_id="%s",frozen_index="%s",action="delete_loop_stop",'
                        'message="No deletable files remain"' % (now_ts(), pid, name))
            expired = batches = None
            hist = None

            # ---- final metrics from what is left ---------------------------
            count = max(ds.count, 0)
            frozen_mb = ceil_mb(ds.total)
            if count > 0 and remaining_oldest is not None:
                oldest_s = remaining_oldest
                oldest_age = trunc_days(now - oldest_s)
            else:
                count = 0 if remaining_oldest is None else count
                oldest_age = 0

            log.line(
                'timestamp="%s",process_id="%s",frozen_index="%s",action="deletion_summary",'
                'deleted_size_mb="%s",time_taken_sec="%d",'
                'message="Total size deleted and time taken to bring index within limits"'
                % (now_ts(), pid, name, kb_to_mb_str(ds.deleted_kb), int(time.time() - start)))

        if count > 0:
            log.line(
                'timestamp="%s",process_id="%s",frozen_index="%s",action="final_summary",'
                'earliest_log_date="%s",latest_log_date="%s",final_frozen_size_mb="%d",'
                'current_frozen_days_with_logs="%d",message="Final summary after processing"'
                % (now_ts(), pid, name, local_date(oldest_s), local_date(newest_s),
                   frozen_mb, oldest_age))
        else:
            log.line(
                'timestamp="%s",process_id="%s",frozen_index="%s",action="final_summary",'
                'final_frozen_size_mb="%d",current_frozen_days_with_logs="%d",'
                'message="Final summary after processing"'
                % (now_ts(), pid, name, frozen_mb, 0))

    def _batches(self, name, path, hist, need, cutoff, budget):
        """
        Yield (selected_sorted, oldest_s_after_this_batch) in strictly
        oldest-first order, holding at most ~budget entries at a time.
        Normally this is a single batch (one extra walk).
        """
        groups, boundary, rem, after_key_s = plan_hour_batches(hist, need, cutoff, budget)
        for gi, g in enumerate(groups):
            lo, hi = g[0], g[-1]
            full, bfiles = [], []
            for kind, p, st in self._walk(name, path):
                if kind != KIND_FILE:
                    continue
                ns = st.st_mtime_ns
                s = ns_to_s(ns)
                h = s // HOUR
                if h < lo or h > hi:
                    continue
                item = (ns, p, disk_bytes(st), s)
                if h == boundary:
                    bfiles.append(item)
                else:
                    full.append(item)
            self._held(len(full) + len(bfiles))
            full.sort()
            kept_s = None
            if bfiles:
                exp_b = [t for t in bfiles if t[3] <= cutoff]
                live_b = [t for t in bfiles if t[3] > cutoff]
                bfiles = None
                chosen, kept_ns = plan_deletions(exp_b, live_b, rem)
                full.extend(chosen)
                if kept_ns is not None:
                    kept_s = ns_to_s(kept_ns)
            if gi + 1 < len(groups):
                after = hist[groups[gi + 1][0]][2]
            else:
                cands = [x for x in (kept_s, after_key_s) if x is not None]
                after = min(cands) if cands else None
            yield full, after

    def _delete_batch(self, pid, name, selected, after_s, ds,
                      limit_bytes, size_limit_mb, retention_days):
        """
        Delete `selected` oldest first while limits are exceeded.
        Returns (status, oldest_remaining_s); status is 'done' (limits met),
        'failed' (stop: rm failed) or 'continue' (batch exhausted).
        """
        log = self.log
        i, n = 0, len(selected)
        while i < n:
            o_s = selected[i][3] if ds.count > 0 else None
            if not ds.exceeds(o_s, limit_bytes, retention_days):
                return "done", o_s
            _ns, fpath, fbytes, f_s = selected[i]
            try:
                st = os.lstat(fpath)
                if not stat_mod.S_ISREG(st.st_mode):
                    raise FileNotFoundError(fpath)
            except FileNotFoundError:
                # removed by someone else in the meantime: just account for it
                ds.total -= fbytes
                ds.count -= 1
                i += 1
                continue
            except OSError:
                st = None
            if st is not None:
                fbytes = disk_bytes(st)
                f_s = epoch_s(st)
            fkb = ceil_kb(fbytes)
            file_age = trunc_days(int(time.time()) - f_s)
            cur_mb = ceil_mb(ds.total)

            # No priority between the two rules: report every rule this file breaks.
            size_hit = cur_mb > size_limit_mb
            days_hit = file_age > retention_days
            if size_hit and days_hit:
                del_reason = ("reason=size_limit_exceeded|retention_days_exceeded,"
                              "overage_mb=%d,overage_days=%d"
                              % (cur_mb - size_limit_mb, file_age - retention_days))
            elif size_hit:
                del_reason = "reason=size_limit_exceeded,overage_mb=%d" % (cur_mb - size_limit_mb)
            elif days_hit:
                del_reason = "reason=retention_days_exceeded,overage_days=%d" % (file_age - retention_days)
            else:
                # file was rewritten/touched after the scan and is young now: keep it
                i += 1
                continue

            log.line(
                'timestamp="%s",process_id="%s",frozen_index="%s",action="%s",'
                'deleted_file="%s",deleted_file_size_mb="%s",deleted_file_age_days="%d",'
                '%s,message="%s"'
                % (now_ts(), pid, name,
                   "dry_run_deleting_file" if self.dry_run else "deleting_file",
                   fpath, kb_to_mb_str(fkb), file_age, del_reason,
                   "DRY RUN: file would be deleted to comply with policy" if self.dry_run
                   else "Deleting file to comply with policy"))

            if not self.dry_run:
                try:
                    os.remove(fpath)
                except FileNotFoundError:
                    pass  # rm -f semantics
                except OSError as exc:
                    log.line(
                        'timestamp="%s",process_id="%s",frozen_index="%s",action="delete_failed",'
                        'deleted_file="%s",message="rm failed; stopping delete loop to avoid spinning (%s)"'
                        % (now_ts(), pid, name, fpath, exc.strerror or exc.__class__.__name__))
                    return "failed", f_s
                if os.path.lexists(fpath):
                    log.line(
                        'timestamp="%s",process_id="%s",frozen_index="%s",action="delete_failed",'
                        'deleted_file="%s",message="File still present after rm; stopping delete loop to avoid spinning"'
                        % (now_ts(), pid, name, fpath))
                    return "failed", f_s
                self.cleanup_candidates.add(os.path.dirname(fpath))

            ds.deleted_kb += fkb
            ds.total -= fbytes
            ds.count -= 1
            i += 1
        return "continue", (after_s if ds.count > 0 else None)

    # -- empty directory cleanup --------------------------------------------
    def cleanup_empty_folders(self):
        """
        Remove empty non-index directories. Only directories that were empty
        during the scan, or that contained a deleted file, are visited; then
        we climb towards the index root while rmdir succeeds. No extra full
        walk of the tree is needed.
        """
        if self.dry_run:
            self.cleanup_candidates.clear()
            return
        base_len = len(self.frozen_path.rstrip("/\\"))
        # deepest first so a chain of empty dirs is removed bottom-up
        for cand in sorted(self.cleanup_candidates, key=lambda p: (-p.count(os.sep), p)):
            p = cand
            while p and p not in self.index_roots and len(p) > base_len:
                try:
                    os.rmdir(p)
                except OSError:
                    break  # not empty / already gone / no permission
                self.log.line(
                    'timestamp="%s",action="deleted_empty_dir",deleted_dir="%s",'
                    'message="Removed empty directory"' % (now_ts(), p))
                parent = os.path.dirname(p)
                if parent == p:
                    break
                p = parent
        self.cleanup_candidates.clear()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def build_arg_parser():
    env = os.environ
    ap = argparse.ArgumentParser(
        description="Splunk Frozen Retention Policy v%s (size MB + retention days per index)" % VERSION)
    ap.add_argument("--frozen-path", default=env.get("FROZEN_PATH", DEFAULT_FROZEN_PATH))
    ap.add_argument("--config", default=env.get("CONFIG_FILE", DEFAULT_CONFIG_FILE))
    ap.add_argument("--log-file", default=env.get("LOG_FILE", DEFAULT_LOG_FILE))
    ap.add_argument("--lock-file", default=env.get("LOCK_FILE", DEFAULT_LOCK_FILE))
    ap.add_argument("--max-batch-files", type=int,
                    default=int(env.get("MAX_BATCH_FILES", DEFAULT_MAX_BATCH_FILES)),
                    help="max file entries held in RAM at once (default %(default)s, "
                         "~80MB); bigger = fewer walks on huge backlogs")
    ap.add_argument("--dry-run", action="store_true",
                    help="log what would be deleted; delete nothing")
    ap.add_argument("--stdout", action="store_true", help="also print log lines to stdout")
    ap.add_argument("--version", action="version", version=VERSION)
    return ap


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    frozen_path = args.frozen_path.rstrip("/\\") or args.frozen_path
    log = Logger(args.log_file, echo=args.stdout)

    lock = InstanceLock(args.lock_file)
    if not lock.acquire():
        log.line('timestamp="%s",action="skipped_locked",'
                 'message="Another Splunk Frozen Retention Policy run is active"' % now_ts())
        log.close()
        return 0
    try:
        if not os.path.isfile(args.config):
            log.line('timestamp="%s",action="error",message="Config file not found: %s"'
                     % (now_ts(), args.config))
            return 1
        if not os.path.isdir(frozen_path):
            log.line('timestamp="%s",action="error",message="Frozen path not found: %s"'
                     % (now_ts(), frozen_path))
            return 1

        def on_invalid(lineno, line):
            log.line('timestamp="%s",action="config_line_ignored",config_line="%d",'
                     'message="Invalid config line ignored: %s"'
                     % (now_ts(), lineno, line.replace('"', "'")))

        limits = parse_config(args.config, on_invalid)
        RetentionPolicy(frozen_path, limits, log, dry_run=args.dry_run,
                        max_batch_files=args.max_batch_files).run()
        return 0
    finally:
        log.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
