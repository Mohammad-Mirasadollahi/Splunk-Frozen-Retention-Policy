# -*- coding: utf-8 -*-
"""
Harder tests for splunk_frozen_retention_policy.py

* Differential fuzzing against an independent re-implementation of the
  original Bash algorithm (oracle), on random trees, for several memory
  budgets (batching must never change the result or the deletion order).
* Bounded memory on a big backlog, walk counts.
* Races: file touched / created / removed while the policy runs.
* Odd inputs: BOM config, future mtimes, size=0, days=0, ties, unicode,
  quotes, newlines and non-UTF-8 bytes in names, symlinks, deep trees,
  permission errors, many indexes, interrupt safety.
"""
import os
import random
import shutil
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import splunk_frozen_retention_policy as frp  # noqa: E402
from test_splunk_frozen_retention_policy import (  # noqa: E402
    DAY, MB, Env, make_file, measured_mb, parse_line)

POSIX = os.name == "posix"
IS_ROOT = POSIX and hasattr(os, "geteuid") and os.geteuid() == 0
NS = frp.NS


def set_mtime(path, sec):
    os.utime(path, ns=(sec * NS, sec * NS), follow_symlinks=False) if POSIX \
        else os.utime(path, ns=(sec * NS, sec * NS))


# --------------------------------------------------------------------------- #
# Oracle: straight port of the Bash v1.1.0 loop (sort all, delete oldest,
# re-measure, repeat). Uses os.walk/os.lstat, not the code under test.
# --------------------------------------------------------------------------- #
def scan_like_du_find(root):
    dir_bytes = frp.disk_bytes(os.stat(root))
    files = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        for d in dns:
            p = os.path.join(dp, d)
            st = os.lstat(p)
            if os.path.isdir(p) and not os.path.islink(p) and POSIX:
                # (Windows reports sub-dir sizes inconsistently between
                #  os.lstat and DirEntry; on Linux both are st_blocks*512)
                dir_bytes += frp.disk_bytes(st)
        for f in fns:
            p = os.path.join(dp, f)
            st = os.lstat(p)
            if frp.stat_mod.S_ISREG(st.st_mode):
                files.append((st.st_mtime_ns, p, frp.disk_bytes(st)))
    return dir_bytes, files


def oracle(root, size_mb, days, now):
    dir_bytes, files = scan_like_du_find(root)
    files.sort()
    total = dir_bytes + sum(f[2] for f in files)
    deleted = []
    i = 0
    loop_stop = False
    exceeded = False
    while True:
        rem = files[i:]
        size_over = frp.ceil_mb(total) > size_mb
        ret_over = bool(rem) and frp.trunc_days(now - frp.ns_to_s(rem[0][0])) > days
        if not (size_over or ret_over):
            break
        exceeded = True
        if not rem:
            loop_stop = True
            break
        deleted.append(rem[0][1])
        total -= rem[0][2]
        i += 1
    rest = files[i:]
    age = frp.trunc_days(now - frp.ns_to_s(rest[0][0])) if rest else 0
    return {
        "exceeded": exceeded,
        "deleted": deleted,
        "remaining": sorted(f[1] for f in rest),
        "final_mb": frp.ceil_mb(total),
        "final_age": age,
        "loop_stop": loop_stop,
    }


NAMES = ["a", "b c", "دیتا", "x_y", "db", "rawdata", "Bucket-1"]
SIZES = [0, 1, 500, 4096, 5000, 70000, 200000, 300000, 700000]


def build_random_index(rnd, root, now):
    os.makedirs(root, exist_ok=True)
    dirs = [root]
    for _ in range(rnd.randint(0, 6)):
        parent = rnd.choice(dirs)
        d = os.path.join(parent, rnd.choice(NAMES) + str(rnd.randint(0, 9)))
        os.makedirs(d, exist_ok=True)
        if d not in dirs:
            dirs.append(d)
    shared = now - rnd.randint(0, 60) * DAY - rnd.randint(120, DAY - 120)
    for k in range(rnd.randint(0, 25)):
        p = os.path.join(rnd.choice(dirs), "f%02d_%s.dat" % (k, rnd.choice(NAMES)))
        with open(p, "wb") as fh:
            fh.write(b"\1" * rnd.choice(SIZES))
        r = rnd.random()
        if r < 0.2:
            t = shared                                  # mtime ties -> path order
        elif r < 0.27:
            t = now + rnd.randint(120, 5 * DAY)         # mtime in the future
        else:
            t = now - rnd.randint(0, 60) * DAY - rnd.randint(120, DAY - 120)
        set_mtime(p, t)


class TestOracleDifferential(unittest.TestCase):
    """Random trees: Python policy == Bash algorithm, for every memory budget."""

    TRIALS = int(os.environ.get("FRP_FUZZ_TRIALS", "30"))
    BUDGETS = (1, 3, 10 ** 6)

    def _one(self, seed, budget):
        rnd = random.Random(seed)
        e = Env()
        try:
            now = int(time.time())
            conf, expect = [], {}
            for ix in range(3):
                name = "idx%d" % ix
                build_random_index(rnd, e.p(name), now)
                tot = measured_mb(e.p(name))
                size = rnd.randint(0, tot + 1)
                days = rnd.randint(0, 70)
                conf.append("index=%s,size=%d,days=%d" % (name, size, days))
                expect[name] = oracle(e.p(name), size, days, now)
            e.write_conf("\n".join(conf) + "\n")
            captured = {}
            real_run = frp.RetentionPolicy.run

            def run(self_):
                captured["p"] = self_
                return real_run(self_)

            with mock.patch.object(frp.RetentionPolicy, "run", run):
                self.assertEqual(e.run("--max-batch-files", str(budget)), 0)

            for name, exp in expect.items():
                ctx = "seed=%d budget=%d index=%s" % (seed, budget, name)
                got_del = [x["deleted_file"] for x in e.events(name, "deleting_file")]
                self.assertEqual(got_del, exp["deleted"], ctx)
                left = []
                for dp, _dn, fns in os.walk(e.p(name)):
                    left.extend(os.path.join(dp, f) for f in fns)
                self.assertEqual(sorted(left), exp["remaining"], ctx)
                self.assertEqual(bool(e.events(name, "exceeds_limit")), exp["exceeded"], ctx)
                self.assertEqual(bool(e.events(name, "delete_loop_stop")), exp["loop_stop"], ctx)
                fs = e.events(name, "final_summary")
                self.assertEqual(len(fs), 1, ctx)
                self.assertEqual(int(fs[0]["final_frozen_size_mb"]), exp["final_mb"], ctx)
                self.assertEqual(int(fs[0]["current_frozen_days_with_logs"]), exp["final_age"], ctx)
                self.assertTrue(os.path.isdir(e.p(name)), ctx)
            self.assertEqual(e.events(action="error"), [])
            self.assertEqual(e.events(action="delete_failed"), [])
        finally:
            e.cleanup()

    def test_fuzz(self):
        for seed in range(self.TRIALS):
            for budget in self.BUDGETS:
                self._one(seed, budget)


# --------------------------------------------------------------------------- #
# Rule: whichever limit (size or days) is reached first is applied;
# neither has priority over the other.
# --------------------------------------------------------------------------- #
class TestWhicheverLimitFirst(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def _names(self, idx, action="deleting_file"):
        return [os.path.basename(x["deleted_file"]) for x in self.e.events(idx, action)]

    def test_days_reached_first_size_not_reached(self):
        """Time limit hit, size far below limit -> days rule is applied."""
        e = self.e
        make_file(e.p("t", "old.log"), 1, 40)
        make_file(e.p("t", "new.log"), 1, 2)
        e.write_conf("index=t,size=10000,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("t")), ["new.log"])
        self.assertEqual(self._names("t"), ["old.log"])
        ev = e.events("t", "deleting_file")[0]
        self.assertEqual(ev["reason"], "retention_days_exceeded")
        self.assertEqual(e.events("t", "exceeds_limit")[0]["reason"], "retention_days_exceeded")

    def test_size_reached_first_days_not_reached(self):
        """Size limit hit, every file is young -> size rule is applied anyway."""
        e = self.e
        make_file(e.p("s", "a.log"), 3, 3)
        make_file(e.p("s", "b.log"), 3, 2)
        make_file(e.p("s", "c.log"), 3, 1)
        e.write_conf("index=s,size=7,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(sorted(os.listdir(e.p("s"))), ["b.log", "c.log"])
        self.assertEqual(self._names("s"), ["a.log"])
        self.assertEqual(e.events("s", "deleting_file")[0]["reason"], "size_limit_exceeded")
        self.assertEqual(e.events("s", "exceeds_limit")[0]["reason"], "size_limit_exceeded")

    def test_size_satisfied_does_not_stop_days(self):
        """Size is fixed after 1 delete, but days still needs more -> keep deleting."""
        e = self.e
        make_file(e.p("b1", "o1.log"), 8, 120)
        make_file(e.p("b1", "o2.log"), 1, 110)
        make_file(e.p("b1", "o3.log"), 1, 100)
        make_file(e.p("b1", "young.log"), 1, 1)
        e.write_conf("index=b1,size=5,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("b1")), ["young.log"])
        evs = e.events("b1", "deleting_file")
        self.assertEqual([os.path.basename(x["deleted_file"]) for x in evs],
                         ["o1.log", "o2.log", "o3.log"])
        self.assertEqual([x["reason"] for x in evs],
                         ["size_limit_exceeded|retention_days_exceeded",
                          "retention_days_exceeded", "retention_days_exceeded"])

    def test_reason_lists_every_rule_the_file_breaks(self):
        """Per deleted file: size only / days only / both -> reason and overages match."""
        e = self.e
        make_file(e.p("r", "both.log"), 6, 50)      # old AND index over size
        make_file(e.p("r", "days.log"), 1, 40)      # old, size already fine
        make_file(e.p("r", "size1.log"), 3, 5)      # young, index over size
        make_file(e.p("r", "size2.log"), 3, 4)
        make_file(e.p("r", "keep.log"), 1, 1)
        # 14 MB, limit 3: both.log (-> ~8), days.log (-> ~7), size1 (-> ~4), size2 (-> ~1)
        e.write_conf("index=r,size=3,days=30\n")
        self.assertEqual(e.run(), 0)
        evs = {os.path.basename(x["deleted_file"]): x for x in e.events("r", "deleting_file")}
        self.assertEqual(sorted(evs), ["both.log", "days.log", "size1.log", "size2.log"])
        self.assertEqual(os.listdir(e.p("r")), ["keep.log"])

        b = evs["both.log"]
        self.assertEqual(b["reason"], "size_limit_exceeded|retention_days_exceeded")
        self.assertEqual(int(b["overage_days"]), 20)
        self.assertGreaterEqual(int(b["overage_mb"]), 11)
        self.assertRegex(b["_raw"], r',reason=[a-z_|]+,overage_mb=\d+,overage_days=\d+,message="')

        d = evs["days.log"]  # index is still over size here too -> both rules
        self.assertEqual(d["reason"], "size_limit_exceeded|retention_days_exceeded")
        self.assertEqual(int(d["overage_days"]), 10)

        for n in ("size1.log", "size2.log"):  # young -> only size
            self.assertEqual(evs[n]["reason"], "size_limit_exceeded", n)
            self.assertNotIn("overage_days", evs[n], n)

    def test_reason_days_only_when_size_fine(self):
        e = self.e
        make_file(e.p("d", "old.log"), 1, 40)
        make_file(e.p("d", "new.log"), 1, 1)
        e.write_conf("index=d,size=1000,days=30\n")
        self.assertEqual(e.run(), 0)
        ev = e.events("d", "deleting_file")[0]
        self.assertEqual(ev["reason"], "retention_days_exceeded")
        self.assertNotIn("overage_mb", ev)

    def test_days_satisfied_does_not_stop_size(self):
        """Days is fixed after 1 delete, but size still needs more -> keep deleting young files."""
        e = self.e
        make_file(e.p("b2", "old.log"), 1, 40)
        make_file(e.p("b2", "y1.log"), 2, 5)
        make_file(e.p("b2", "y2.log"), 2, 4)
        make_file(e.p("b2", "y3.log"), 2, 3)
        make_file(e.p("b2", "y4.log"), 2, 2)
        # 9 MB (+ dir blocks on Linux); limit 5 -> after old,y1,y2 = 4 MB (+4 KB) <= 5
        e.write_conf("index=b2,size=5,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(sorted(os.listdir(e.p("b2"))), ["y3.log", "y4.log"])
        self.assertLessEqual(measured_mb(e.p("b2")), 5)
        self.assertEqual(self._names("b2"), ["old.log", "y1.log", "y2.log"])
        self.assertEqual(e.events("b2", "exceeds_limit")[0]["reason"],
                         "size_limit_exceeded | retention_days_exceeded")

    def test_neither_reached_nothing_deleted(self):
        e = self.e
        make_file(e.p("n", "a.log"), 1, 29)
        e.write_conf("index=n,size=5,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("n")), ["a.log"])
        self.assertEqual(e.events("n", "exceeds_limit"), [])

    def test_result_is_union_of_both_rules(self):
        """Random check: deleted set == what days needs  UNION  what size needs."""
        rnd = random.Random(7)
        for trial in range(40):
            e = Env()
            try:
                now = int(time.time())
                ages = [rnd.randint(0, 60) for _ in range(rnd.randint(1, 12))]
                mtimes = {}
                for k, a in enumerate(ages):
                    p = make_file(e.p("u", "f%02d.log" % k), 0, 0, extra_bytes=rnd.choice([1, 200000, 600000]))
                    mtimes[p] = now - a * DAY - 600 - k
                    set_mtime(p, mtimes[p])
                tot = measured_mb(e.p("u"))
                size, days = rnd.randint(0, tot + 1), rnd.randint(0, 60)
                e.write_conf("index=u,size=%d,days=%d\n" % (size, days))
                # what each rule would delete on its own
                only_days = set(oracle(e.p("u"), 10 ** 9, days, now)["deleted"])
                only_size = oracle(e.p("u"), size, 10 ** 9, now)["deleted"]
                self.assertEqual(e.run(), 0)
                got = [x["deleted_file"] for x in e.events("u", "deleting_file")]
                ctx = "trial=%d size=%d days=%d" % (trial, size, days)
                self.assertEqual(set(got), only_days | set(only_size), ctx)
                # oldest first, whichever rule asked for the file
                self.assertEqual(got, sorted(got, key=lambda p: (mtimes[p], p)), ctx)
            finally:
                e.cleanup()


# --------------------------------------------------------------------------- #
# Bounded memory on a large backlog
# --------------------------------------------------------------------------- #
class TestBoundedMemory(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def _backlog(self, idx, n, per_hour, start_days):
        now = int(time.time())
        for i in range(n):
            p = self.e.p(idx, "db_%04d" % (i // 40), "j%05d.gz" % i)
            if i % 40 == 0:
                os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(b"z" * 1000)
            t = now - start_days * DAY - (n - i) * (3600 // per_hour)  # j00000 oldest
            set_mtime(p, t)
        return ["j%05d.gz" % i for i in range(n)]

    def _run(self, budget):
        captured = {}
        real_run = frp.RetentionPolicy.run

        def run(self_):
            captured["p"] = self_
            return real_run(self_)

        with mock.patch.object(frp.RetentionPolicy, "run", run):
            self.assertEqual(self.e.run("--max-batch-files", str(budget)), 0)
        return captured["p"]

    def test_retention_backlog_batched_oldest_first(self):
        e = self.e
        names = self._backlog("bl", 2400, per_hour=12, start_days=40)
        make_file(e.p("bl", "young.log"), 0, 1, extra_bytes=10)
        e.write_conf("index=bl,size=100000,days=30\n")
        pol = self._run(100)
        self.assertLessEqual(pol.peak_held, 100 + 12, "must hold <= budget (+1 hour)")
        self.assertGreater(pol.walks["bl"], 2, "backlog bigger than budget -> batches")
        dels = [os.path.basename(x["deleted_file"]) for x in e.events("bl", "deleting_file")]
        self.assertEqual(dels, names, "every expired file, strictly oldest first")
        self.assertEqual(os.listdir(e.p("bl")), ["young.log"])

    def test_size_backlog_batched_exact(self):
        e = self.e
        names = self._backlog("sz", 1500, per_hour=6, start_days=0)
        tot = measured_mb(e.p("sz"))
        limit = max(1, tot // 3)
        e.write_conf("index=sz,size=%d,days=365\n" % limit)
        exp = oracle(e.p("sz"), limit, 365, int(time.time()))
        pol = self._run(50)
        self.assertLessEqual(pol.peak_held, 50 + 6)
        dels = [x["deleted_file"] for x in e.events("sz", "deleting_file")]
        self.assertEqual(dels, exp["deleted"])
        self.assertLessEqual(measured_mb(e.p("sz")), limit)
        self.assertEqual([os.path.basename(x) for x in dels], names[:len(dels)])

    def test_default_budget_single_pass(self):
        e = self.e
        self._backlog("bl", 600, per_hour=12, start_days=40)
        e.write_conf("index=bl,size=100000,days=30\n")
        pol = self._run(frp.DEFAULT_MAX_BATCH_FILES)
        self.assertEqual(pol.walks["bl"], 1)


class TestHourPlanner(unittest.TestCase):
    def test_plan_hour_batches_groups_and_boundary(self):
        H = frp.HOUR
        hist = {10: [3, 300, 10 * H + 5], 11: [3, 300, 11 * H], 12: [3, 300, 12 * H],
                13: [3, 300, 13 * H + 1]}
        groups, b, rem, after = frp.plan_hour_batches(hist, need_bytes=650, cutoff_s=0, budget=4)
        self.assertEqual(b, 12)
        self.assertEqual(rem, 50)
        self.assertEqual(after, 13 * H + 1)
        self.assertEqual(groups, [[10], [11], [12]])
        groups, b, rem, after = frp.plan_hour_batches(hist, 650, 0, budget=6)
        self.assertEqual(groups, [[10, 11], [12]])
        # retention boundary beyond size boundary
        groups, b, rem, after = frp.plan_hour_batches(hist, 100, 11 * H + 30, budget=100)
        self.assertEqual(b, 11)
        self.assertEqual(groups, [[10, 11]])
        # need more than everything -> all
        groups, b, rem, after = frp.plan_hour_batches(hist, 10 ** 9, 0, budget=100)
        self.assertEqual(b, frp.INF)
        self.assertIsNone(after)
        # nothing needed
        self.assertEqual(frp.plan_hour_batches(hist, 0, 0, 5)[0], [])


# --------------------------------------------------------------------------- #
# Races with Splunk / other processes
# --------------------------------------------------------------------------- #
class TestRaces(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def test_file_touched_after_scan_is_kept_and_loop_continues(self):
        e = self.e
        make_file(e.p("r", "a.log"), 0, 100, extra_bytes=10)
        make_file(e.p("r", "b.log"), 0, 90, extra_bytes=10)
        make_file(e.p("r", "c.log"), 0, 80, extra_bytes=10)
        e.write_conf("index=r,size=1000,days=30\n")
        real = os.lstat

        def lstat(p, *a, **k):
            if p.endswith("a.log"):
                t = time.time()
                os.utime(p, (t, t))  # re-written by someone right now
            return real(p, *a, **k)

        with mock.patch.object(frp.os, "lstat", side_effect=lstat):
            self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("r")), ["a.log"])
        dels = [os.path.basename(x["deleted_file"]) for x in e.events("r", "deleting_file")]
        self.assertEqual(dels, ["b.log", "c.log"])

    def test_new_frozen_bucket_arrives_during_run(self):
        e = self.e
        make_file(e.p("n", "old1.log"), 2, 10)
        make_file(e.p("n", "old2.log"), 2, 9)
        e.write_conf("index=n,size=3,days=365\n")
        real = os.remove
        created = []

        def remove(p):
            real(p)
            if not created:
                created.append(make_file(e.p("n", "db_new", "fresh.log"), 1, 0))

        with mock.patch.object(frp.os, "remove", side_effect=remove):
            self.assertEqual(e.run(), 0)
        self.assertTrue(os.path.exists(created[0]), "a fresh bucket must never be deleted")

    def test_whole_index_removed_by_someone_else(self):
        e = self.e
        make_file(e.p("gone", "x", "a.log"), 1, 100)
        e.write_conf("index=gone,size=1000,days=1\n")
        real = os.lstat
        done = []

        def lstat(p, *a, **k):
            if not done:
                done.append(1)
                shutil.rmtree(e.p("gone", "x"))
            return real(p, *a, **k)

        with mock.patch.object(frp.os, "lstat", side_effect=lstat):
            self.assertEqual(e.run(), 0)
        self.assertEqual(e.events(action="error"), [])
        self.assertEqual(len(e.events("gone", "final_summary")), 1)

    def test_interrupt_releases_lock(self):
        e = self.e
        os.makedirs(e.p("i"))
        e.write_conf("index=i,size=1,days=1\n")
        with mock.patch.object(frp.RetentionPolicy, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                e.run()
        lk = frp.InstanceLock(e.lock)
        self.assertTrue(lk.acquire(), "lock must be released after an interrupt")
        lk.release()


# --------------------------------------------------------------------------- #
# Odd inputs
# --------------------------------------------------------------------------- #
class TestOddInputs(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    def test_bom_config_from_windows_editor(self):
        e = self.e
        make_file(e.p("first", "old.log"), 0, 50, extra_bytes=10)
        with open(e.conf, "wb") as fh:
            fh.write(b"\xef\xbb\xbfindex=first,size=100,days=30\r\nindex=second,size=1,days=1\r\n")
        self.assertEqual(e.run(), 0)
        self.assertFalse(os.path.exists(e.p("first", "old.log")), "BOM must not hide line 1")
        self.assertEqual(e.events(action="config_line_ignored"), [])

    def test_size_zero_deletes_every_file_keeps_root(self):
        e = self.e
        make_file(e.p("z", "a", "b", "f1.log"), 1, 1)
        make_file(e.p("z", "f2.log"), 0, 0, extra_bytes=5)
        e.write_conf("index=z,size=0,days=365\n")
        self.assertEqual(e.run(), 0)
        self.assertTrue(os.path.isdir(e.p("z")))
        self.assertEqual(os.listdir(e.p("z")), [])

    def test_days_zero(self):
        e = self.e
        make_file(e.p("d0", "yesterday.log"), 0, 1, extra_bytes=5)
        make_file(e.p("d0", "hour_ago.log"), 0, 0, extra_bytes=5, seconds_ago=3600)
        e.write_conf("index=d0,size=100,days=0\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("d0")), ["hour_ago.log"])

    def test_future_mtime_not_deleted(self):
        e = self.e
        p = make_file(e.p("fut", "future.log"), 0, 0, extra_bytes=5)
        t = time.time() + 10 * DAY
        os.utime(p, (t, t))
        make_file(e.p("fut", "old.log"), 0, 40, extra_bytes=5)
        e.write_conf("index=fut,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("fut")), ["future.log"])
        fs = e.events("fut", "final_summary")[0]
        # same as bash: (now - future_mtime)/86400 -> negative (clock skew is visible)
        self.assertEqual(fs["current_frozen_days_with_logs"], "-10")

    def test_identical_mtimes_deleted_in_path_order(self):
        e = self.e
        t = int(time.time()) - 100 * DAY
        for n in ("c.log", "a.log", "b.log"):
            p = make_file(e.p("tie", n), 1, 0)
            set_mtime(p, t)
        make_file(e.p("tie", "z_new.log"), 1, 0)
        e.write_conf("index=tie,size=2,days=365\n")
        self.assertEqual(e.run(), 0)
        dels = [os.path.basename(x["deleted_file"]) for x in e.events("tie", "deleting_file")]
        self.assertEqual(dels, sorted(dels))
        self.assertEqual(dels[0], "a.log")

    def test_unicode_names(self):
        e = self.e
        make_file(e.p("فارسی", "پوشه قدیمی", "فایل.log"), 0, 50, extra_bytes=5)
        make_file(e.p("فارسی", "جدید.log"), 0, 1, extra_bytes=5)
        e.write_conf("index=فارسی,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("فارسی")), ["جدید.log"])
        self.assertEqual(len(e.events("فارسی", "deleting_file")), 1)

    def test_many_indexes(self):
        e = self.e
        lines = []
        for i in range(300):
            make_file(e.p("i%03d" % i, "old.log"), 0, 50, extra_bytes=5)
            make_file(e.p("i%03d" % i, "new.log"), 0, 1, extra_bytes=5)
            if i % 2 == 0:
                lines.append("index=i%03d,size=100,days=30" % i)
        e.write_conf("\n".join(lines) + "\n")
        t0 = time.time()
        self.assertEqual(e.run(), 0)
        self.assertLess(time.time() - t0, 60)
        self.assertEqual(len(e.events(action="deleting_file")), 150)
        self.assertEqual(len(e.events(action="skipped_unconfigured")), 150)
        pids = [x["process_id"] for x in e.events(action="final_summary")]
        self.assertEqual(len(pids), 150)

    def test_extra_unknown_keys_ignored(self):
        e = self.e
        make_file(e.p("k", "old.log"), 0, 50, extra_bytes=5)
        e.write_conf("index=k,size=100,days=30,owner=soc\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("k")), [])

    def test_max_batch_files_from_env(self):
        with mock.patch.dict(os.environ, {"MAX_BATCH_FILES": "1234"}):
            a = frp.build_arg_parser().parse_args([])
        self.assertEqual(a.max_batch_files, 1234)

    # ---- POSIX only ------------------------------------------------------
    @unittest.skipUnless(POSIX, "POSIX filenames")
    def test_quotes_and_newline_in_names(self):
        e = self.e
        make_file(e.p("q", 'we"ird.log'), 0, 50, extra_bytes=5)
        make_file(e.p("q", "new\nline.log"), 0, 60, extra_bytes=5)
        make_file(e.p("q", "keep.log"), 0, 1, extra_bytes=5)
        e.write_conf("index=q,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertEqual(os.listdir(e.p("q")), ["keep.log"])

    @unittest.skipUnless(POSIX, "bytes filenames")
    def test_non_utf8_filename(self):
        e = self.e
        d = e.p("bin").encode()
        os.makedirs(d)
        bad = os.path.join(d, b"\xff\xfe-old.log")
        with open(bad, "wb") as fh:
            fh.write(b"x")
        t = time.time() - 50 * DAY
        os.utime(bad, (t, t))
        e.write_conf("index=bin,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertFalse(os.path.exists(bad))
        with open(e.log, "rb") as fh:
            raw = fh.read()
        raw.decode("utf-8")  # log must stay valid UTF-8
        self.assertIn(b"-old.log", raw)

    @unittest.skipUnless(POSIX, "symlinks")
    def test_symlinks_never_followed_or_deleted(self):
        e = self.e
        outside = os.path.join(e.root, "outside")
        target = make_file(os.path.join(outside, "precious.log"), 1, 300)
        os.makedirs(e.p("s"))
        os.symlink(target, e.p("s", "file_link.log"))
        os.symlink(outside, e.p("s", "dir_link"))
        make_file(e.p("s", "old.log"), 0, 100, extra_bytes=5)
        e.write_conf("index=s,size=0,days=1\n")
        self.assertEqual(e.run(), 0)
        self.assertTrue(os.path.exists(target))
        self.assertTrue(os.path.islink(e.p("s", "file_link.log")))
        self.assertTrue(os.path.islink(e.p("s", "dir_link")))
        self.assertFalse(os.path.exists(e.p("s", "old.log")))
        for x in e.events(action="deleting_file"):
            self.assertNotIn("precious", x["deleted_file"])

    @unittest.skipUnless(POSIX, "symlinked index root")
    def test_symlinked_index_root_is_processed_not_removed(self):
        e = self.e
        real_dir = os.path.join(e.root, "real_idx")
        make_file(os.path.join(real_dir, "sub", "old.log"), 0, 100, extra_bytes=5)
        os.symlink(real_dir, e.p("linked"))
        e.write_conf("index=linked,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertTrue(os.path.islink(e.p("linked")))
        self.assertEqual(os.listdir(real_dir), [])

    @unittest.skipUnless(POSIX, "deep paths")
    def test_very_deep_tree(self):
        e = self.e
        parts = ["d"] * 400
        deep = make_file(e.p("deep", *parts, "old.log"), 0, 100, extra_bytes=5)
        make_file(e.p("deep", "keep.log"), 0, 1, extra_bytes=5)
        e.write_conf("index=deep,size=100,days=30\n")
        self.assertEqual(e.run(), 0)
        self.assertFalse(os.path.exists(deep))
        self.assertEqual(os.listdir(e.p("deep")), ["keep.log"])
        self.assertEqual(len(e.events(action="deleted_empty_dir")), 400)

    @unittest.skipUnless(POSIX and not IS_ROOT, "needs a non-root user")
    def test_unreadable_subdir_is_skipped(self):
        e = self.e
        make_file(e.p("p", "locked", "old.log"), 0, 100, extra_bytes=5)
        make_file(e.p("p", "old2.log"), 0, 100, extra_bytes=5)
        os.chmod(e.p("p", "locked"), 0)
        try:
            e.write_conf("index=p,size=100,days=30\n")
            self.assertEqual(e.run(), 0)
            self.assertEqual(e.events(action="error"), [])
            self.assertFalse(os.path.exists(e.p("p", "old2.log")))
        finally:
            os.chmod(e.p("p", "locked"), 0o755)


if __name__ == "__main__":
    unittest.main(verbosity=2)
