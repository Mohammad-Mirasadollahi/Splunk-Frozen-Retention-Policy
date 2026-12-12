# -*- coding: utf-8 -*-
"""
Tests for splunk_frozen_retention_policy.py

Run:   python -m unittest discover -s tests -v
  or:  python -m pytest tests -v

Covers every scenario of the original TEST.sh (F1..F25) plus unit tests for
the config parser, the streaming deletion planner (checked against a brute
force reference on random data), failure handling, dry-run and efficiency
(number of tree walks, bounded memory).
"""
import contextlib
import io
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import splunk_frozen_retention_policy as frp  # noqa: E402

MB = 1024 * 1024
DAY = 86400
_CHUNK = b"\0" * MB

TS_RE = r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}'
KV_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^,]*))')


def make_file(path, mb=1, days_ago=0, extra_bytes=0, seconds_ago=None):
    """Create a file of `mb` MiB with mtime `days_ago` days (+60s) in the past."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as fh:
        for _ in range(mb):
            fh.write(_CHUNK)
        if extra_bytes:
            fh.write(b"\0" * extra_bytes)
    if seconds_ago is None:
        seconds_ago = days_ago * DAY + 60
    t = time.time() - seconds_ago
    os.utime(path, (t, t))
    return path


def sha(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(MB), b""):
            h.update(blk)
    return h.hexdigest()


def measured_mb(path):
    """Size exactly as the policy measures it (du -m style)."""
    total = 0
    for kind, _p, st in frp.iter_tree(path):
        if kind != frp.KIND_EMPTY_DIR:
            total += frp.disk_bytes(st)
    return frp.ceil_mb(total)


def parse_line(line):
    out = {}
    for m in KV_RE.finditer(line):
        out[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
    return out


class Env(object):
    """Temporary frozen root + config + log + lock."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="frp_test_")
        self.frozen = os.path.join(self.root, "frozen")
        os.makedirs(self.frozen)
        self.conf = os.path.join(self.root, "index_size.conf")
        self.log = os.path.join(self.root, "log", "Splunk_Frozen_Data.log")
        self.lock = os.path.join(self.root, "lock", "frp.lock")

    def write_conf(self, text, mode="w"):
        with open(self.conf, mode, newline="", encoding="utf-8") as fh:
            fh.write(text)

    def run(self, *extra, **over):
        argv = ["--frozen-path", over.get("frozen", self.frozen),
                "--config", over.get("conf", self.conf),
                "--log-file", over.get("log", self.log),
                "--lock-file", over.get("lock", self.lock)]
        argv.extend(extra)
        return frp.main(argv)

    def p(self, *parts):
        return os.path.join(self.frozen, *parts)

    def lines(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return fh.read().splitlines()

    def events(self, index=None, action=None):
        out = []
        for i, ln in enumerate(self.lines()):
            kv = parse_line(ln)
            if index is not None and kv.get("frozen_index") != index:
                continue
            if action is not None and kv.get("action") != action:
                continue
            kv["_lineno"] = i
            kv["_raw"] = ln
            out.append(kv)
        return out

    def first_line(self, index, action, contains=None):
        for e in self.events(index, action):
            if contains is None or contains in e["_raw"]:
                return e["_lineno"]
        return -1

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


# =========================================================================== #
# Full scenario: port of the original TEST.sh fixtures (F1..F25)
# =========================================================================== #
class TestFullScenario(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        e = cls.env = Env()
        # A) retention_short_span: all files old, short span
        make_file(e.p("retention_short_span", "old_a.log"), 2, 100)
        make_file(e.p("retention_short_span", "old_b.log"), 2, 97)
        # B) size_over: 4+4 MB, limit 5 -> delete older only
        make_file(e.p("size_over", "older.log"), 4, 10)
        make_file(e.p("size_over", "newer.log"), 4, 1)
        # C) unconfigured: must never be touched
        make_file(e.p("unconfigured", "keep_me.log"), 4, 200)
        cls.unconf_sha = sha(e.p("unconfigured", "keep_me.log"))
        cls.unconf_mtime = os.stat(e.p("unconfigured", "keep_me.log")).st_mtime_ns
        # D) empty configured index
        os.makedirs(e.p("empty_idx"))
        # E) within limits
        make_file(e.p("within_limits", "ok.log"), 1, 2)
        cls.within_sha = sha(e.p("within_limits", "ok.log"))
        # F) empty nested cleanup
        make_file(e.p("empty_nested", "bucket", "db", "stale.log"), 1, 90)
        make_file(e.p("empty_nested", "fresh.log"), 1, 3)
        # G) both limits
        make_file(e.p("both_limits", "ancient_big.log"), 8, 120)
        make_file(e.p("both_limits", "ancient_small.log"), 2, 110)
        # H) commented out
        make_file(e.p("commented_out", "poison.log"), 3, 200)
        cls.comment_sha = sha(e.p("commented_out", "poison.log"))
        # I) spaces in names
        make_file(e.p("space_names", "sub dir", "old file.log"), 2, 90)
        make_file(e.p("space_names", "sub dir", "new file.log"), 2, 2)
        # J) size cascade 3x3MB limit 7
        make_file(e.p("size_cascade", "a_oldest.log"), 3, 30)
        make_file(e.p("size_cascade", "b_mid.log"), 3, 20)
        make_file(e.p("size_cascade", "c_newest.log"), 3, 5)
        # K) partial retention
        make_file(e.p("partial_retention", "old1.log"), 1, 80)
        make_file(e.p("partial_retention", "old2.log"), 1, 70)
        make_file(e.p("partial_retention", "young.log"), 1, 5)
        # L) age == retention -> keep
        make_file(e.p("age_at_limit", "exact30.log"), 1, 30)
        cls.age_exact_sha = sha(e.p("age_at_limit", "exact30.log"))
        # M) size == limit -> keep
        make_file(e.p("size_at_limit", "fit.log"), 2, 1)
        size_at_limit_mb = measured_mb(e.p("size_at_limit"))
        cls.size_at_limit_sha = sha(e.p("size_at_limit", "fit.log"))
        # N) deep nest cleanup with sibling kept
        make_file(e.p("good_after_bad", "deep", "a", "b", "stale.log"), 1, 60)
        make_file(e.p("good_after_bad", "keep_branch", "live.log"), 1, 3)
        # CRLF index
        make_file(e.p("crlf_idx", "old_crlf.log"), 1, 45)
        # spaced config keys
        make_file(e.p("spaced_cfg", "old.log"), 1, 40)
        # 'retention=' legacy alias still works
        make_file(e.p("legacy_key", "old.log"), 1, 40)
        make_file(e.p("legacy_key", "new.log"), 1, 1)
        # bad config dirs that must never be processed
        make_file(e.p("bad_alpha", "x.log"), 1, 300)
        make_file(e.p("bad_incomplete", "x.log"), 1, 300)
        # hidden dir directly under frozen root: ignored like bash */ glob
        make_file(e.p(".hidden", "x.log"), 1, 300)

        e.write_conf(
            "# Real-test config\n"
            "# index=commented_out,size=1,days=1\n"
            "\n"
            "index=retention_short_span,size=5000,days=30\n"
            "\n"
            "index=size_over,size=5,days=365\n"
            "index=empty_idx,size=100,days=30\n"
            "index=within_limits,size=50,days=30\n"
            "index=empty_nested,size=5000,days=30\n"
            "index=both_limits,size=5,days=30\n"
            "index=space_names,size=5000,days=30\n"
            "index=size_cascade,size=7,days=365\n"
            "index=partial_retention,size=5000,days=30\n"
            "index=age_at_limit,size=5000,days=30\n"
            "index=good_after_bad,size=5000,days=30\n"
            "# bad lines must be ignored by parser:\n"
            "index=bad_alpha,size=abc,days=30\n"
            "index=bad_incomplete,size=10\n"
            "index = spaced_cfg , size = 5000 , days = 30\n"
            "index=legacy_key,size=5000,retention=30\n"
            "index=.hidden,size=1,days=1\n"
            "index=size_at_limit,size=%d,days=365\n"
            "index=crlf_idx,size=5000,days=30\r\n" % size_at_limit_mb)

        cls.rc = e.run()

    @classmethod
    def tearDownClass(cls):
        cls.env.cleanup()

    # helpers
    def assertLogHas(self, index, action, contains=None):
        self.assertGreaterEqual(self.env.first_line(index, action, contains), 0,
                                "missing log %s/%s/%s" % (index, action, contains))

    def assertNoLog(self, index, action):
        self.assertEqual(self.env.events(index, action), [], "unexpected %s/%s" % (index, action))

    def test_exit_code(self):
        self.assertEqual(self.rc, 0)

    # F1
    def test_f1_retention_age(self):
        e = self.env
        self.assertEqual(os.listdir(e.p("retention_short_span")), [])
        ev = e.events("retention_short_span", "exceeds_limit")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["reason"], "retention_days_exceeded")
        self.assertEqual(ev[0]["overage_days"], "70")
        self.assertLogHas("retention_short_span", "deletion_summary")
        a = e.first_line("retention_short_span", "deleting_file", "old_a.log")
        b = e.first_line("retention_short_span", "deleting_file", "old_b.log")
        self.assertGreaterEqual(a, 0)
        self.assertGreater(b, a, "oldest must be deleted first")

    # F2
    def test_f2_size_limit(self):
        e = self.env
        self.assertLessEqual(measured_mb(e.p("size_over")), 5)
        self.assertFalse(os.path.exists(e.p("size_over", "older.log")))
        self.assertTrue(os.path.exists(e.p("size_over", "newer.log")))
        dels = e.events("size_over", "deleting_file")
        self.assertEqual(len(dels), 1)
        self.assertIn("older.log", dels[0]["deleted_file"])
        self.assertEqual(dels[0]["reason"], "size_limit_exceeded")
        exc = e.first_line("size_over", "exceeds_limit")
        self.assertTrue(0 <= exc < dels[0]["_lineno"])
        self.assertIn("size_limit_exceeded", e.events("size_over", "exceeds_limit")[0]["reason"])

    # F3
    def test_f3_unconfigured_untouched(self):
        e = self.env
        f = e.p("unconfigured", "keep_me.log")
        self.assertTrue(os.path.exists(f))
        self.assertEqual(sha(f), self.unconf_sha)
        self.assertEqual(os.stat(f).st_mtime_ns, self.unconf_mtime)
        ev = e.events("unconfigured", "skipped_unconfigured")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["final_frozen_size_mb"], str(measured_mb(e.p("unconfigured"))))
        self.assertNoLog("unconfigured", "deleting_file")
        self.assertNoLog("unconfigured", "exceeds_limit")

    # F4
    def test_f4_empty_index(self):
        e = self.env
        self.assertTrue(os.path.isdir(e.p("empty_idx")))
        ev = e.events("empty_idx", "final_summary")
        self.assertEqual(len(ev), 1)
        self.assertNotIn("earliest_log_date", ev[0])
        self.assertEqual(ev[0]["current_frozen_days_with_logs"], "0")
        self.assertNoLog("empty_idx", "exceeds_limit")
        self.assertNoLog("empty_idx", "deleting_file")

    # F5
    def test_f5_within_limits(self):
        e = self.env
        self.assertEqual(sha(e.p("within_limits", "ok.log")), self.within_sha)
        self.assertLogHas("within_limits", "final_summary")
        for a in ("exceeds_limit", "deleting_file", "deletion_summary"):
            self.assertNoLog("within_limits", a)

    # F6
    def test_f6_empty_nested_cleanup(self):
        e = self.env
        self.assertTrue(os.path.exists(e.p("empty_nested", "fresh.log")))
        self.assertFalse(os.path.exists(e.p("empty_nested", "bucket", "db", "stale.log")))
        self.assertFalse(os.path.exists(e.p("empty_nested", "bucket")))
        self.assertTrue(os.path.isdir(e.p("empty_nested")))
        dirs = [x for x in e.events(action="deleted_empty_dir")]
        removed = [x["deleted_dir"] for x in dirs]
        self.assertIn(e.p("empty_nested", "bucket"), removed)
        self.assertIn(e.p("empty_nested", "bucket", "db"), removed)
        done = e.first_line(None, "empty_folder_cleanup_done")
        self.assertGreater(done, max(x["_lineno"] for x in dirs))

    # F7
    def test_f7_both_limits(self):
        e = self.env
        self.assertLessEqual(measured_mb(e.p("both_limits")), 5)
        self.assertEqual(os.listdir(e.p("both_limits")), [])
        reason = e.events("both_limits", "exceeds_limit")[0]["reason"]
        self.assertEqual(reason, "size_limit_exceeded | retention_days_exceeded")
        raw = e.events("both_limits", "exceeds_limit")[0]["_raw"]
        self.assertRegex(raw, r"overage_mb=\d+,overage_days=\d+,")
        big = e.first_line("both_limits", "deleting_file", "ancient_big.log")
        small = e.first_line("both_limits", "deleting_file", "ancient_small.log")
        self.assertTrue(0 <= big < small)
        # big breaks BOTH rules (no priority -> both reported), small only retention
        evs = e.events("both_limits", "deleting_file")
        self.assertEqual(evs[0]["reason"], "size_limit_exceeded|retention_days_exceeded")
        self.assertRegex(evs[0]["_raw"],
                         r",reason=size_limit_exceeded\|retention_days_exceeded,overage_mb=\d+,overage_days=90,message=")
        self.assertEqual(evs[1]["reason"], "retention_days_exceeded")
        self.assertEqual(evs[1]["overage_days"], "80")

    # F8
    def test_f8_comment_not_parsed(self):
        e = self.env
        self.assertLogHas("retention_short_span", "final_summary")
        self.assertLogHas("size_over", "final_summary")
        self.assertEqual(sha(e.p("commented_out", "poison.log")), self.comment_sha)
        self.assertLogHas("commented_out", "skipped_unconfigured")
        self.assertNoLog("commented_out", "deleting_file")
        self.assertNoLog("commented_out", "exceeds_limit")

    # F13
    def test_f13_final_summary_for_all_configured(self):
        for idx in ("retention_short_span", "size_over", "empty_idx", "within_limits",
                    "empty_nested", "both_limits", "space_names", "size_cascade",
                    "partial_retention", "age_at_limit", "size_at_limit",
                    "good_after_bad", "spaced_cfg", "crlf_idx", "legacy_key"):
            self.assertEqual(len(self.env.events(idx, "final_summary")), 1, idx)

    # F15
    def test_f15_spaces_in_paths(self):
        e = self.env
        self.assertFalse(os.path.exists(e.p("space_names", "sub dir", "old file.log")))
        self.assertTrue(os.path.exists(e.p("space_names", "sub dir", "new file.log")))
        ev = e.events("space_names", "deleting_file")
        self.assertEqual(ev[0]["deleted_file"], e.p("space_names", "sub dir", "old file.log"))

    # F16
    def test_f16_size_cascade(self):
        e = self.env
        self.assertFalse(os.path.exists(e.p("size_cascade", "a_oldest.log")))
        self.assertTrue(os.path.exists(e.p("size_cascade", "b_mid.log")))
        self.assertTrue(os.path.exists(e.p("size_cascade", "c_newest.log")))
        ev = e.events("size_cascade", "deleting_file")
        self.assertEqual(len(ev), 1)
        self.assertIn("a_oldest.log", ev[0]["deleted_file"])
        self.assertLessEqual(measured_mb(e.p("size_cascade")), 7)

    # F17
    def test_f17_partial_retention(self):
        e = self.env
        self.assertFalse(os.path.exists(e.p("partial_retention", "old1.log")))
        self.assertFalse(os.path.exists(e.p("partial_retention", "old2.log")))
        self.assertTrue(os.path.exists(e.p("partial_retention", "young.log")))
        ev = e.events("partial_retention", "deleting_file")
        self.assertEqual(len(ev), 2)
        self.assertIn("old1.log", ev[0]["deleted_file"])
        self.assertIn("old2.log", ev[1]["deleted_file"])
        fs = e.events("partial_retention", "final_summary")[0]
        self.assertEqual(fs["current_frozen_days_with_logs"], "5")

    # F18
    def test_f18_age_equal_limit_kept(self):
        e = self.env
        self.assertEqual(sha(e.p("age_at_limit", "exact30.log")), self.age_exact_sha)
        self.assertNoLog("age_at_limit", "exceeds_limit")
        self.assertNoLog("age_at_limit", "deleting_file")
        fs = e.events("age_at_limit", "final_summary")[0]
        self.assertEqual(fs["current_frozen_days_with_logs"], "30")

    # F19
    def test_f19_size_equal_limit_kept(self):
        e = self.env
        self.assertEqual(sha(e.p("size_at_limit", "fit.log")), self.size_at_limit_sha)
        self.assertNoLog("size_at_limit", "exceeds_limit")
        self.assertNoLog("size_at_limit", "deleting_file")

    # F20
    def test_f20_bad_config_lines(self):
        e = self.env
        self.assertEqual(len(e.events("bad_alpha", "skipped_unconfigured")), 1)
        self.assertEqual(len(e.events("bad_incomplete", "skipped_unconfigured")), 1)
        self.assertTrue(os.path.exists(e.p("bad_alpha", "x.log")))
        self.assertTrue(os.path.exists(e.p("bad_incomplete", "x.log")))
        ignored = e.events(action="config_line_ignored")
        self.assertEqual(len(ignored), 2)
        self.assertFalse(os.path.exists(e.p("good_after_bad", "deep")))
        self.assertTrue(os.path.exists(e.p("good_after_bad", "keep_branch", "live.log")))
        self.assertTrue(os.path.isdir(e.p("good_after_bad")))

    # F21
    def test_f21_crlf(self):
        self.assertFalse(os.path.exists(self.env.p("crlf_idx", "old_crlf.log")))
        self.assertLogHas("crlf_idx", "exceeds_limit")

    # F22
    def test_f22_spaced_keys(self):
        self.assertFalse(os.path.exists(self.env.p("spaced_cfg", "old.log")))
        self.assertLogHas("spaced_cfg", "final_summary")

    def test_legacy_retention_key(self):
        self.assertFalse(os.path.exists(self.env.p("legacy_key", "old.log")))
        self.assertTrue(os.path.exists(self.env.p("legacy_key", "new.log")))

    def test_hidden_dirs_ignored(self):
        self.assertTrue(os.path.exists(self.env.p(".hidden", "x.log")))
        self.assertEqual(self.env.events(".hidden"), [])

    # F23
    def test_f23_process_id_format(self):
        ids = [x["process_id"] for x in self.env.events() if "process_id" in x]
        self.assertTrue(ids)
        for pid in ids:
            self.assertRegex(pid, r"^[0-9A-F]{6}$")
        # one id per index, consistent across its lines
        per_idx = {}
        for x in self.env.events():
            if "process_id" in x:
                per_idx.setdefault(x["frozen_index"], set()).add(x["process_id"])
        for idx, s in per_idx.items():
            self.assertEqual(len(s), 1, idx)

    # F24
    def test_f24_isolation(self):
        self.assertTrue(os.path.exists(self.env.p("within_limits", "ok.log")))
        self.assertTrue(os.path.exists(self.env.p("unconfigured", "keep_me.log")))

    def test_log_line_formats(self):
        """Every action keeps exactly the field layout of the bash script."""
        pats = {
            "exceeds_limit": r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="[^"]+",action="exceeds_limit",reason="[^"]+",(overage_mb=\d+|overage_days=\d+|overage_mb=\d+,overage_days=\d+),exceeds_limit_frozen_size_mb="\d+",frozen_size_limit_mb="\d+",current_frozen_days_with_logs="\d+",frozen_retention_days="\d+",message="Index exceeds defined limits"$',
            "deleting_file": r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="[^"]+",action="deleting_file",deleted_file="[^"]+",deleted_file_size_mb="\d+\.\d{2}",deleted_file_age_days="\d+",reason=(size_limit_exceeded,overage_mb=\d+|retention_days_exceeded,overage_days=\d+|size_limit_exceeded\|retention_days_exceeded,overage_mb=\d+,overage_days=\d+),message="Deleting file to comply with policy"$',
            "deletion_summary": r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="[^"]+",action="deletion_summary",deleted_size_mb="\d+\.\d{2}",time_taken_sec="\d+",message="Total size deleted and time taken to bring index within limits"$',
            "final_summary": r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="[^"]+",action="final_summary",(earliest_log_date="\d{4}-\d{2}-\d{2}",latest_log_date="\d{4}-\d{2}-\d{2}",)?final_frozen_size_mb="\d+",current_frozen_days_with_logs="\d+",message="Final summary after processing"$',
            "skipped_unconfigured": r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="[^"]+",action="skipped_unconfigured",final_frozen_size_mb="\d+",message="Index not defined in config; left unchanged"$',
            "deleted_empty_dir": r'^timestamp="%s",action="deleted_empty_dir",deleted_dir="[^"]+",message="Removed empty directory"$',
            "empty_folder_cleanup_done": r'^timestamp="%s",action="empty_folder_cleanup_done",message="Empty non-index directories cleaned"$',
            "config_line_ignored": r'^timestamp="%s",action="config_line_ignored",config_line="\d+",message="Invalid config line ignored: [^"]*"$',
        }
        seen = set()
        for ln in self.env.lines():
            action = parse_line(ln).get("action")
            self.assertIn(action, pats, ln)
            self.assertRegex(ln, pats[action] % TS_RE)
            seen.add(action)
        self.assertEqual(seen, set(pats))

    def test_deleted_sizes_reported(self):
        e = self.env
        ev = e.events("size_over", "deleting_file")[0]
        self.assertAlmostEqual(float(ev["deleted_file_size_mb"]), 4.0, delta=0.1)
        summ = e.events("size_over", "deletion_summary")[0]
        self.assertAlmostEqual(float(summ["deleted_size_mb"]), 4.0, delta=0.1)
        fs = e.events("size_over", "final_summary")[0]
        self.assertEqual(fs["final_frozen_size_mb"], str(measured_mb(e.p("size_over"))))


# =========================================================================== #
# Second / third runs: log append (F9), idempotency (F25)
# =========================================================================== #
class TestRepeatRuns(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        make_file(self.e.p("idx", "old.log"), 1, 50)
        make_file(self.e.p("idx", "new.log"), 1, 1)
        self.e.write_conf("index=idx,size=100,days=30\n")

    def tearDown(self):
        self.e.cleanup()

    def test_f9_log_append(self):
        e = self.e
        self.assertEqual(e.run(), 0)
        first = e.lines()[0]
        n = len(e.lines())
        marker = 'timestamp="TEST-MARKER",action="test_marker",message="append-check"'
        with open(e.log, "a") as fh:
            fh.write(marker + "\n")
        self.assertEqual(e.run(), 0)
        self.assertGreater(len(e.lines()), n + 1)
        self.assertEqual(e.lines()[0], first)
        self.assertIn(marker, e.lines())

    def test_f25_idempotent(self):
        e = self.e
        e.run()
        before = len(e.events(action="deleting_file"))
        self.assertEqual(before, 1)
        e.run()
        e.run()
        self.assertEqual(len(e.events(action="deleting_file")), before)


# =========================================================================== #
# Error paths: lock (F10), missing config (F11), missing frozen (F12), rm fail (F14)
# =========================================================================== #
class TestErrorPaths(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def test_f10_lock_held(self):
        e = self.e
        make_file(e.p("idx", "old.log"), 1, 50)
        e.write_conf("index=idx,size=100,days=30\n")
        holder = frp.InstanceLock(e.lock)
        self.assertTrue(holder.acquire())
        try:
            self.assertEqual(e.run(), 0)
        finally:
            holder.release()
        self.assertEqual(len(e.events(action="skipped_locked")), 1)
        self.assertRegex(e.lines()[0], r'^timestamp="%s",action="skipped_locked",message="Another Splunk Frozen Retention Policy run is active"$' % TS_RE)
        self.assertTrue(os.path.exists(e.p("idx", "old.log")), "must not touch data while locked")
        # lock released -> normal run works
        self.assertEqual(e.run(), 0)
        self.assertFalse(os.path.exists(e.p("idx", "old.log")))

    def test_f11_missing_config(self):
        e = self.e
        rc = e.run(conf=os.path.join(e.root, "no_such.conf"))
        self.assertEqual(rc, 1)
        self.assertIn("Config file not found", "\n".join(e.lines()))
        self.assertEqual(e.events(action="error")[0]["action"], "error")

    def test_f12_missing_frozen(self):
        e = self.e
        e.write_conf("index=idx,size=1,days=1\n")
        rc = e.run(frozen=os.path.join(e.root, "no_frozen"))
        self.assertEqual(rc, 1)
        self.assertIn("Frozen path not found", "\n".join(e.lines()))

    def test_f14_rm_failure_stops_loop(self):
        e = self.e
        make_file(e.p("rm_fail_idx", "stuck.log"), 8, 1)
        make_file(e.p("rm_fail_idx", "next.log"), 1, 0)
        e.write_conf("index=rm_fail_idx,size=1,days=365\n")
        calls = []

        def boom(path, *a, **k):
            calls.append(path)
            raise PermissionError(13, "Operation not permitted", path)

        with mock.patch.object(frp.os, "remove", side_effect=boom):
            t0 = time.time()
            self.assertEqual(e.run(), 0)
            self.assertLess(time.time() - t0, 10)
        self.assertEqual(len(calls), 1, "must stop after the first failure")
        self.assertTrue(os.path.exists(e.p("rm_fail_idx", "stuck.log")))
        ev = e.events("rm_fail_idx", "delete_failed")
        self.assertEqual(len(ev), 1)
        self.assertIn("rm failed", ev[0]["message"])
        self.assertEqual(len(e.events("rm_fail_idx", "deletion_summary")), 1)
        self.assertEqual(e.events("rm_fail_idx", "deletion_summary")[0]["deleted_size_mb"], "0.00")
        self.assertEqual(len(e.events("rm_fail_idx", "final_summary")), 1)

    def test_file_still_present_after_rm(self):
        e = self.e
        make_file(e.p("imm", "stuck.log"), 3, 1)
        e.write_conf("index=imm,size=1,days=365\n")
        with mock.patch.object(frp.os, "remove", lambda p: None):
            self.assertEqual(e.run(), 0)
        ev = e.events("imm", "delete_failed")
        self.assertEqual(len(ev), 1)
        self.assertIn("still present", ev[0]["message"])

    def test_delete_loop_stop_when_nothing_left(self):
        """Directories alone exceed the limit -> delete all files then stop."""
        e = self.e
        make_file(e.p("dirs_idx", "a", "f1.log"), 1, 1)
        make_file(e.p("dirs_idx", "b", "f2.log"), 1, 2)
        e.write_conf("index=dirs_idx,size=1,days=365\n")
        real = frp.disk_bytes

        def fake(st):
            if frp.stat_mod.S_ISDIR(st.st_mode):
                return 2 * MB  # pretend directory metadata is huge
            return real(st)

        with mock.patch.object(frp, "disk_bytes", side_effect=fake):
            self.assertEqual(e.run(), 0)
        self.assertEqual(len(e.events("dirs_idx", "deleting_file")), 2)
        self.assertEqual(len(e.events("dirs_idx", "delete_loop_stop")), 1)
        self.assertRegex(e.events("dirs_idx", "delete_loop_stop")[0]["_raw"],
                         r'^timestamp="%s",process_id="[0-9A-F]{6}",frozen_index="dirs_idx",action="delete_loop_stop",message="No deletable files remain"$' % TS_RE)

    def test_file_vanishes_before_delete(self):
        e = self.e
        make_file(e.p("v", "a.log"), 1, 100)
        make_file(e.p("v", "b.log"), 1, 90)
        e.write_conf("index=v,size=1000,days=30\n")
        real_lstat = os.lstat

        def lstat(p, *a, **k):
            if p.endswith("a.log") and os.path.exists(p):
                os.unlink(p)  # someone else removed it right now
            return real_lstat(p, *a, **k)

        with mock.patch.object(frp.os, "lstat", side_effect=lstat):
            self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("v")), [])
        self.assertEqual(len(e.events("v", "deleting_file")), 1)

    def test_unexpected_error_in_one_index_does_not_stop_others(self):
        e = self.e
        make_file(e.p("a_bad", "x.log"), 1, 100)
        make_file(e.p("b_good", "x.log"), 1, 100)
        e.write_conf("index=a_bad,size=10,days=1\nindex=b_good,size=10,days=1\n")
        real = frp.RetentionPolicy.process_index

        def pi(self_, pid, name, *a):
            if name == "a_bad":
                raise RuntimeError("synthetic")
            return real(self_, pid, name, *a)

        with mock.patch.object(frp.RetentionPolicy, "process_index", pi):
            self.assertEqual(e.run(), 0)
        self.assertEqual(len(e.events("a_bad", "error")), 1)
        self.assertFalse(os.path.exists(e.p("b_good", "x.log")))


# =========================================================================== #
# Dry run
# =========================================================================== #
class TestDryRun(unittest.TestCase):
    def test_dry_run_deletes_nothing(self):
        e = Env()
        try:
            make_file(e.p("idx", "deep", "old.log"), 3, 100)
            make_file(e.p("idx", "new.log"), 3, 1)
            os.makedirs(e.p("idx", "empty_dir"))
            e.write_conf("index=idx,size=4,days=30\n")
            self.assertEqual(e.run("--dry-run"), 0)
            self.assertTrue(os.path.exists(e.p("idx", "deep", "old.log")))
            self.assertTrue(os.path.isdir(e.p("idx", "empty_dir")))
            self.assertEqual(e.events("idx", "deleting_file"), [])
            ev = e.events("idx", "dry_run_deleting_file")
            self.assertEqual(len(ev), 1)
            self.assertIn("old.log", ev[0]["deleted_file"])
            self.assertEqual(e.events(action="deleted_empty_dir"), [])
        finally:
            e.cleanup()


# =========================================================================== #
# Config parser
# =========================================================================== #
class TestConfig(unittest.TestCase):
    def parse(self, text):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "c.conf")
            with open(p, "w", newline="") as fh:
                fh.write(text)
            bad = []
            res = frp.parse_config(p, lambda n, l: bad.append(n))
            return res, bad
        finally:
            shutil.rmtree(d)

    def test_days_key(self):
        res, bad = self.parse("index=a,size=10,days=5\n")
        self.assertEqual(res, {"a": (10, 5)})
        self.assertEqual(bad, [])

    def test_retention_alias_and_days_preferred(self):
        res, _ = self.parse("index=a,size=10,retention=5\nindex=b,size=1,days=2,retention=9\n")
        self.assertEqual(res, {"a": (10, 5), "b": (1, 2)})

    def test_any_key_order_spaces_crlf_case(self):
        res, _ = self.parse("  Days = 3 , INDEX = x ,size=7\r\n")
        self.assertEqual(res, {"x": (7, 3)})

    def test_comments_blank_invalid(self):
        res, bad = self.parse(
            "# index=c,size=1,days=1\n\n   \n  # indented comment\n"
            "index=a,size=-1,days=1\nindex=b,size=1.5,days=1\nindex=c,size=1\n"
            "index=,size=1,days=1\nindex=../x,size=1,days=1\nindex=d,size=1,days=x\n"
            "garbage\nindex=ok,size=0,days=0")
        self.assertEqual(res, {"ok": (0, 0)})
        self.assertEqual(bad, [5, 6, 7, 8, 9, 10, 11])

    def test_last_duplicate_wins(self):
        res, _ = self.parse("index=a,size=1,days=1\nindex=a,size=2,days=3\n")
        self.assertEqual(res, {"a": (2, 3)})

    def test_shipped_config_is_valid(self):
        p = os.path.join(os.path.dirname(HERE), "index_size.conf")
        bad = []
        res = frp.parse_config(p, lambda n, l: bad.append(n))
        self.assertEqual(bad, [])
        self.assertEqual(len(res), 9)
        self.assertEqual(res["index1"], (100, 7))


# =========================================================================== #
# Planner: streaming heap vs brute force
# =========================================================================== #
def brute_force(files, cutoff_s, need):
    """Reference: sort all, take oldest prefix until need met and no expired left."""
    files = sorted(files, key=lambda t: (t[0], t[1]))
    sel, freed = [], 0
    for f in files:
        if freed >= need and f[3] > cutoff_s:
            break
        sel.append(f)
        freed += f[2]
    rest = files[len(sel):]
    return sel, (rest[0][0] if rest else None)


class TestPlanner(unittest.TestCase):
    def test_random_against_brute_force(self):
        rnd = random.Random(1234)
        for trial in range(1500):
            n = rnd.randint(0, 60)
            now = 10 ** 9
            files = []
            for i in range(n):
                s = now - rnd.randint(0, 100) * DAY - rnd.randint(0, DAY - 1)
                ns = s * frp.NS + rnd.choice([0, 0, rnd.randint(0, 999)])
                files.append((ns, "f%04d" % rnd.randint(0, 50), rnd.randint(0, 50) * 4096, s))
            # make (ns, path) unique like a real filesystem
            seen, uniq = set(), []
            for f in files:
                if (f[0], f[1]) not in seen:
                    seen.add((f[0], f[1]))
                    uniq.append(f)
            files = uniq
            cutoff = now - rnd.randint(0, 120) * DAY
            total = sum(f[2] for f in files)
            need = total - rnd.randint(0, total + 10)
            expired = [f for f in files if f[3] <= cutoff]
            live = [f for f in files if f[3] > cutoff]
            rnd.shuffle(live)
            got, kept = frp.plan_deletions(expired, iter(live), need)
            exp, exp_kept = brute_force(files, cutoff, need)
            self.assertEqual(got, exp, "trial %d" % trial)
            self.assertEqual(kept, exp_kept, "trial %d" % trial)

    def test_heap_memory_bounded(self):
        """Only the files that must go are kept in memory, not the whole index."""
        n = 200000
        peak = [0]
        real_push = frp.heapq.heappush
        heap_ref = {}

        def push(h, item):
            real_push(h, item)
            heap_ref["h"] = h
            if len(h) > peak[0]:
                peak[0] = len(h)

        gen = ((i * frp.NS, "f%d" % i, 1000, i) for i in range(n, 0, -1))  # newest first: worst case
        with mock.patch.object(frp.heapq, "heappush", push):
            sel, kept = frp.plan_deletions([], gen, 50 * 1000)
        self.assertEqual(len(sel), 50)
        self.assertEqual([s[3] for s in sel], list(range(1, 51)))
        self.assertEqual(kept, 51 * frp.NS)
        self.assertLessEqual(peak[0], 51)


# =========================================================================== #
# Efficiency / scale behaviour
# =========================================================================== #
class TestEfficiency(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def _many(self, idx, n, start_days=0):
        base = time.time()
        for i in range(n):
            p = self.e.p(idx, "db_%03d" % (i // 50), "f%05d.dat" % i)
            d = os.path.dirname(p)
            if not os.path.isdir(d):
                os.makedirs(d)
            with open(p, "wb") as fh:
                fh.write(b"x" * 10000)
            t = base - (start_days * DAY) - (n - i) * 60  # f00000 is oldest
            os.utime(p, (t, t))

    def test_walk_counts(self):
        e = self.e
        self._many("clean", 300)
        self._many("ret_only", 300, start_days=40)
        self._many("size", 3000)
        e.write_conf("index=clean,size=1000,days=30\n"
                     "index=ret_only,size=1000,days=30\n"
                     "index=size,size=10,days=365\n")
        captured = {}
        real_run = frp.RetentionPolicy.run

        def run(self_):
            captured["p"] = self_
            return real_run(self_)

        with mock.patch.object(frp.RetentionPolicy, "run", run):
            self.assertEqual(e.run(), 0)
        walks = captured["p"].walks
        self.assertEqual(walks["clean"], 1, "clean index must be walked once")
        self.assertEqual(walks["ret_only"], 1, "retention-only cleanup needs a single walk")
        self.assertEqual(walks["size"], 2, "size cleanup needs at most two walks")

        # size index: exactly the oldest files were removed, newest kept
        remaining = sorted(
            os.path.basename(os.path.join(dp, f))
            for dp, _dn, fn in os.walk(e.p("size")) for f in fn)
        self.assertLessEqual(measured_mb(e.p("size")), 10)
        names = ["f%05d.dat" % i for i in range(3000)]
        self.assertEqual(remaining, names[len(names) - len(remaining):])
        dels = [x["deleted_file"] for x in e.events("size", "deleting_file")]
        self.assertEqual([os.path.basename(x) for x in dels], names[:len(dels)])
        # ret_only fully removed and its bucket dirs cleaned
        self.assertEqual(os.listdir(e.p("ret_only")), [])
        self.assertEqual(len(os.listdir(e.p("clean"))), 6)

    def test_no_per_file_rescan(self):
        """Deleting N files must not rescan the tree N times (bash was O(N^2))."""
        e = self.e
        self._many("big", 2000, start_days=100)
        e.write_conf("index=big,size=100000,days=30\n")
        calls = [0]
        real = frp.os.scandir

        def sd(p):
            calls[0] += 1
            return real(p)

        with mock.patch.object(frp.os, "scandir", side_effect=sd):
            t0 = time.time()
            self.assertEqual(e.run(), 0)
            elapsed = time.time() - t0
        self.assertEqual(len(e.events("big", "deleting_file")), 2000)
        n_dirs = 2000 // 50 + 1
        # one listing of frozen root + one walk of the index (each dir once)
        self.assertLessEqual(calls[0], 1 + n_dirs + 1)
        self.assertLess(elapsed, 60)


# =========================================================================== #
# Helpers
# =========================================================================== #
class TestHelpers(unittest.TestCase):
    def test_ceil_mb(self):
        self.assertEqual(frp.ceil_mb(0), 0)
        self.assertEqual(frp.ceil_mb(1), 1)
        self.assertEqual(frp.ceil_mb(MB), 1)
        self.assertEqual(frp.ceil_mb(MB + 1), 2)

    def test_trunc_days(self):
        self.assertEqual(frp.trunc_days(DAY * 2 + 5), 2)
        self.assertEqual(frp.trunc_days(-5), 0)
        self.assertEqual(frp.trunc_days(-DAY - 5), -1)

    def test_kb_to_mb_str(self):
        self.assertEqual(frp.kb_to_mb_str(512), "0.50")
        self.assertEqual(frp.kb_to_mb_str(4096), "4.00")

    def test_iter_tree_empty_and_symlink(self):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "a", "empty"))
            make_file(os.path.join(d, "a", "f.log"), 0, 0, extra_bytes=10)
            outside = tempfile.mkdtemp()
            make_file(os.path.join(outside, "secret.log"), 0, 0, extra_bytes=10)
            try:
                os.symlink(outside, os.path.join(d, "link"), target_is_directory=True)
                linked = True
            except (OSError, NotImplementedError):
                linked = False
            items = list(frp.iter_tree(d))
            files = [p for k, p, _ in items if k == frp.KIND_FILE]
            empties = [p for k, p, _ in items if k == frp.KIND_EMPTY_DIR]
            self.assertEqual(files, [os.path.join(d, "a", "f.log")])
            self.assertEqual(empties, [os.path.join(d, "a", "empty")])
            if linked:
                self.assertFalse(any("secret" in p for _, p, _ in items))
            shutil.rmtree(outside)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_stdout_echo(self):
        e = Env()
        try:
            e.write_conf("index=idx,size=1,days=1\n")
            os.makedirs(e.p("idx"))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                e.run("--stdout")
            self.assertIn('action="final_summary"', buf.getvalue())
        finally:
            e.cleanup()

    def test_env_defaults(self):
        with mock.patch.dict(os.environ, {"FROZEN_PATH": "/x", "CONFIG_FILE": "/c",
                                          "LOG_FILE": "/l", "LOCK_FILE": "/k"}):
            a = frp.build_arg_parser().parse_args([])
        self.assertEqual((a.frozen_path, a.config, a.log_file, a.lock_file),
                         ("/x", "/c", "/l", "/k"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
