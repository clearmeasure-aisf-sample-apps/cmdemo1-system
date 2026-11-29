"""Unit tests of the factory watchdog: the shared guards, the comment rules, check 1 (GPU health) and the
shared entry (no network, no Pi).

Run: python3 -m unittest factory/pi/test_watchdog.py
"""
import contextlib, datetime as dt, io, json, os, re, subprocess, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gpu as G
import watchdog as W
import item_loop as L
from test_item_loop import fake_modules   # the shared save/swap/restore helper, kept with the sibling test file's helpers (#940)

T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)

class Guards(unittest.TestCase):
    """The shared hard-rule guards every watchdog check must obey."""

    def test_excluded_reuses_item_loop_rules_plus_652_and_1672(self):
        self.assertEqual(W.EXCLUDED, L.NEVER_MERGE | L.HANDS_OFF | {("cmdemo1-system", 652), ("cmdemo1-workorders", 1672)})
        for repo, issue in W.EXCLUDED:
            self.assertTrue(W.excluded(L.Item(repo, int(issue))))
            self.assertTrue(W.excluded(L.Item(repo, int(str(issue)))))   # issue numbers may arrive as strings
        for repo, issue in (("cmdemo1-workorders", 1), ("cmdemo1-dashboard", 1), ("cmdemo1-system", 1)):
            self.assertFalse(W.excluded(L.Item(repo, int(issue))))

    def test_wip_cap_reuses_item_loop(self):
        self.assertEqual(W.wip_limit("cmdemo1-workorders"), L.wip_limit("cmdemo1-workorders"))
        self.assertEqual(W.wip_limit("cmdemo1-system"), 3)
        self.assertEqual(W.wip_limit("cmdemo1-dashboard"), 8)

    def test_scrub_reuses_item_loop(self):
        url = "https://fake-pro5000.trycloudflare.com/v1"
        out = W.scrub("the url is " + url)
        self.assertIn("[redacted]", out)
        self.assertNotIn("trycloudflare", out)

    def test_skips_alive_progressing_items(self):
        at = L.now()
        s = {"repo": "cmdemo1-workorders", "issue": 7, "stage": "implement", "pid": os.getpid(),
             "progress_at": (at - dt.timedelta(seconds=60)).isoformat()}
        # a live driver that is still progressing is skipped: its item is left to the driver
        self.assertTrue(W.alive_progressing(s, at))
        self.assertFalse(W.alive_progressing(dict(s, progress_at=(at - dt.timedelta(minutes=60)).isoformat()), at))
        self.assertFalse(W.alive_progressing(dict(s, pid=2 ** 22), at))   # a dead pid is not skipped
        # a live, progressing item holds its WIP slot: a check must not open new work there
        self.assertTrue(W.wip_full([(f"r{i}", dict(s)) for i in range(3)], "cmdemo1-workorders", alive=L.pid_alive))
        self.assertFalse(W.wip_full([(f"r{i}", dict(s)) for i in range(2)], "cmdemo1-workorders", alive=L.pid_alive))

class Comments(unittest.TestCase):
    def setUp(self):
        W._gapper.clear()      # the watchdog's own comment tracking is per process: start each test clean

    def test_no_action_posts_no_comment(self):
        def gh(args): raise AssertionError("a no-op check must not call gh")
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "", states=[], gh=gh))
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-system", 652), "hi", states=[], gh=gh))   # excluded item: left alone
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 1672), "hi", states=[], gh=gh))

    def test_alive_progressing_item_is_left_alone(self):
        def gh(args): raise AssertionError("must not call gh")
        at = L.now()
        s = {"repo": "cmdemo1-workorders", "issue": 7, "pid": os.getpid(),
             "progress_at": (at - dt.timedelta(seconds=10)).isoformat()}
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", [("x", s)], gh=gh))

    def test_comment_body_is_scrubbed(self):
        url = "https://fake-pro5000.trycloudflare.com/v1"
        sent = []
        def gh(args):
            with open(args[args.index("--body-file") + 1]) as f: sent.append(f.read())
            return subprocess.CompletedProcess(args, 0, "", "")
        out = W.post_comment(L.Item("cmdemo1-workorders", 7), "done with " + url, states=[], gh=gh)
        self.assertEqual(sent, [out])
        self.assertNotIn(url, out)
        self.assertNotIn("trycloudflare", out)
        self.assertIn("[redacted]", out)

    def test_actions_are_spaced_at_least_61_s(self):
        """The gapper spaces two comments: it remembers what it posted, so it never needs the item's state."""
        sleeps = []
        now = [T0]
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.record(key, lambda: now[0])                  # action A commented at T0
        now[0] = T0 + dt.timedelta(seconds=10)                 # the check acts again ten seconds later
        W._gapper.wait_for_gap(key, None, lambda: now[0], sleep)
        self.assertEqual(sleeps, [51.0])                       # sleeps so action B lands 61 s after action A
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

    def test_two_watchdog_actions_are_spaced_without_any_state(self):
        """The watchdog spaces its own comments: it remembers what it posted, so it never needs the item's state."""
        sleeps = []
        now = [T0]
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.record(key, lambda: now[0])                  # action A commented at T0
        W._gapper.wait_for_gap(key, None, lambda: now[0], sleep)
        self.assertEqual(sleeps, [W.COMMENT_GAP_S])            # the second action waited the whole gap on its own
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

    def test_failed_comment_is_logged_and_nothing_is_recorded(self):
        logs = []
        def gh(args): return subprocess.CompletedProcess(args, 1, "gh: no such issue", "")
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", states=[], gh=gh, log=logs.append))
        self.assertIsNone(W._gapper.last(('cmdemo1-workorders', 7)))
        self.assertTrue(any("watchdog comment on cmdemo1-workorders#7 failed: gh: no such issue" in s for s in logs))

class CommentGapper(unittest.TestCase):
    """The gapper's own API: wait_for_gap and record, with clock and sleep passed as call arguments.
    The clock is a frozen now=[T0] list; sleep appends to a sleeps list and advances now[0] —
    no W.time patching."""
    def setUp(self):
        W._gapper.clear()

    def test_first_call_with_no_stamps_sleeps_nothing(self):
        sleeps = []
        now = [T0]
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.wait_for_gap(key, None, lambda: now[0], sleep)
        self.assertEqual(sleeps, [])
        self.assertEqual(now[0], T0)

    def test_second_call_on_same_key_sleeps_exactly_61_minus_elapsed(self):
        sleeps = []
        now = [T0]
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.record(key, lambda: now[0])   # records T0
        now[0] = T0 + dt.timedelta(seconds=10)   # 10 s have elapsed since the first comment
        W._gapper.wait_for_gap(key, None, lambda: now[0], sleep)
        self.assertEqual(sleeps, [W.COMMENT_GAP_S - 10.0])
        self.assertAlmostEqual(sleeps[0], 51.0)
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

    def test_last_driver_stamp_newer_than_gapper_stamp_wins(self):
        """When the driver's last_comment_at is newer than the gapper's own stamp, the wait starts from
        the driver stamp, not the gapper's."""
        sleeps = []
        # clock is at T0+20 s; the gapper recorded T0; the driver stamped T0+15 s (newer than the gapper)
        now = [T0 + dt.timedelta(seconds=20)]
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.record(key, lambda: T0)   # gapper's stamp: T0
        driver_stamp = (T0 + dt.timedelta(seconds=15)).isoformat()   # driver stamp: T0+15 s (newer)
        W._gapper.wait_for_gap(key, driver_stamp, lambda: now[0], sleep)
        # last = max(T0, T0+15 s) = T0+15 s; elapsed = 20 - 15 = 5 s; wait = 61 - 5 = 56 s
        self.assertEqual(sleeps, [56.0])

    def test_no_sleep_when_gap_already_satisfied(self):
        sleeps = []
        now = [T0 + dt.timedelta(seconds=61)]   # clock is exactly 61 s after the gapper's stamp
        key = ("cmdemo1-workorders", 7)
        def sleep(s): sleeps.append(s); now[0] = now[0] + dt.timedelta(seconds=s)
        W._gapper.record(key, lambda: T0)   # gapper's stamp: T0
        W._gapper.wait_for_gap(key, None, lambda: now[0], sleep)
        self.assertEqual(sleeps, [])   # wait = 61 - 61 = 0, not > 0, so no sleep
        self.assertEqual(now[0], T0 + dt.timedelta(seconds=61))

    def test_record_only_happens_explicitly_failed_post_records_nothing(self):
        """A failed post_comment (gh returns non-zero) never calls record: the gapper's map stays clean."""
        logs = []
        def gh(args): return subprocess.CompletedProcess(args, 1, "gh: no such issue", "")
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", states=[], gh=gh, log=logs.append))
        self.assertIsNone(W._gapper.last(("cmdemo1-workorders", 7)))
        self.assertTrue(any("watchdog comment on cmdemo1-workorders#7 failed: gh: no such issue" in s for s in logs))

HEAD_SHA = "a" * 40

class GpuHealthCheck(unittest.TestCase):
    """Check 1: a down GPU is reported in run_checks' result and log and pick_gpu / gpu_for_item never
    select it; all GPUs healthy is a no-op with no comment."""

    def _run(self, health, log):
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):   # no real drivers on disk: all_states() sees no live items
            return W.run_checks(health=health, log=log, gh=no_prs)

    def test_down_gpu_reported_and_selection_routes_to_the_others(self):
        h = {g: ("HEALTHY", "serves a loaded model (Pi asks for `auto`)") for g in G.GPUS}
        h["ts3"] = ("UNREACHABLE", "no answer (unknown host or timeout)")
        logs = []
        r = self._run(lambda: dict(h), logs.append)
        self.assertEqual(r, [("gpu_health_check", "down: ts3"), ("fix_handoff_check", "ok"), ("red_main_check", "ok"),
                             ("bot_enhancements_check", "ok")])   # the down GPU is in the result; the healthy ones carry on
        self.assertTrue(any("watchdog GPU ts3 (RTX 5060 Ti): UNREACHABLE - no answer (unknown host or timeout)" in s
                            for s in logs))
        up = G.available(h)
        busy = L.busy_gpus([], alive=L.pid_alive)
        for size in ("large", "small"):
            self.assertIn(G.pick_gpu(size, up, busy), ("pro5000", "obs", None))
        self.assertIsNone(L.gpu_for_item("ts3", "small", up, busy)[0])   # a recorded down GPU is waited on, never taken
        self.assertIn(L.gpu_for_item(None, "small", up, busy)[0], ("pro5000", "obs", None))

    def test_all_healthy_is_a_no_op_with_no_comment(self):
        def no_comment(*a, **kw):
            raise AssertionError("a no-op check must not comment")
        with fake_modules({(W, "post_comment"): no_comment}):
            r = self._run(lambda: {g: ("HEALTHY", "serves a loaded model (Pi asks for `auto`)") for g in G.GPUS},
                          lambda s: None)
        self.assertEqual(r, [("gpu_health_check", "ok"), ("fix_handoff_check", "ok"), ("red_main_check", "ok"),
                             ("bot_enhancements_check", "ok")])

    def test_check_failure_is_caught_logged_and_in_the_result(self):
        logs = []
        def boom(repos, gh, health, clock, log):
            raise RuntimeError("token ghp_" + "a" * 30 + " leaked")
        with fake_modules({(W, "CHECKS"): [boom]}):
            r = W.run_checks(log=logs.append)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0][0], "boom")
        self.assertTrue(r[0][1].startswith("error: "))
        self.assertTrue(any("watchdog check boom failed" in s and "[redacted]" in s for s in logs))
        self.assertNotIn("ghp_", r[0][1])
        self.assertNotIn("ghp_", "".join(logs))

class GpuHealthDefault(unittest.TestCase):
    """Check 1's health injection (cmdemo1-system#868): run_checks with no health= uses the driver's shared
    GpuHealthCache, so a fresh cached probe means no network; an injected cache is used as given."""

    def test_run_checks_default_health_is_faked_with_a_fresh_shared_cache(self):
        fake = {g: ("HEALTHY", "serves a loaded model (Pi asks for `auto`)") for g in G.GPUS}
        def no_probe(**kw):
            raise AssertionError("no network: the shared cache is fresh, nothing may probe")
        old = (L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h)
        L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h = (lambda: 1e9, no_probe, 1e9, fake)
        try:
            with tempfile.TemporaryDirectory() as home:
                old_home = L.HOME; L.HOME = home
                try:
                    r = W.run_checks(gh=no_prs, log=lambda s: None)   # no health=: the default is the shared cache
                finally:
                    L.HOME = old_home
        finally:
            L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h = old
        self.assertEqual(r, [("gpu_health_check", "ok"), ("fix_handoff_check", "ok"), ("red_main_check", "ok"),
                             ("bot_enhancements_check", "ok")])

    def test_run_checks_uses_an_injected_health_cache(self):
        calls = []
        def health():
            calls.append(1)
            return {g: ("UNREACHABLE", "down") for g in G.GPUS}
        cache = L.GpuHealthCache(now=lambda: 1e9, health=health)
        with tempfile.TemporaryDirectory() as home:
            old_home = L.HOME; L.HOME = home
            try:
                r = W.run_checks(health=cache, gh=no_prs, log=lambda s: None)
            finally:
                L.HOME = old_home
        self.assertEqual(r, [("gpu_health_check", "no healthy GPU"), ("fix_handoff_check", "ok"), ("red_main_check", "ok"),
                             ("bot_enhancements_check", "ok")])
        self.assertEqual(calls, [1], "the injected cache probed exactly once")

FAIL = "Review → In Progress\n\nReview: FAIL (independent review on the RTX 5070 Ti).\n\n- a finding\n\nSending the findings to Pi."

def c(body, minutes_after_t0):
    return {"body": body, "created_at": (T0 + dt.timedelta(minutes=minutes_after_t0)).isoformat().replace("+00:00", "Z")}

class FixHandoffRule(unittest.TestCase):
    """Check 2's pure rule: a review FAIL whose fix-up hand-off produced no commit and no activity in 20+ min."""
    AT = T0 + dt.timedelta(minutes=30)

    def test_old_fail_with_no_commit_and_no_activity_is_stalled(self):
        self.assertEqual(W.fix_handoff_stalled([c("In Progress → Review", 0), c(FAIL, 5)], None, self.AT),
                         T0 + dt.timedelta(minutes=5))

    def test_heartbeats_are_not_activity(self):
        self.assertIsNotNone(W.fix_handoff_stalled([c(FAIL, 5), c("Status: no progress for 30+ min.", 25)], None, self.AT))

    def test_young_fail_is_not_stalled(self):
        self.assertIsNone(W.fix_handoff_stalled([c(FAIL, 15)], None, self.AT))   # 15 min < 20

    def test_fix_commit_after_the_fail_clears_it(self):
        head = (T0 + dt.timedelta(minutes=12)).isoformat()
        self.assertIsNone(W.fix_handoff_stalled([c(FAIL, 5)], head, self.AT))
        older = (T0 + dt.timedelta(minutes=1)).isoformat()
        self.assertIsNotNone(W.fix_handoff_stalled([c(FAIL, 5)], older, self.AT))   # only commits before the FAIL

    def test_activity_or_an_earlier_flag_clears_it(self):
        self.assertIsNone(W.fix_handoff_stalled([c(FAIL, 5), c("In Progress → Review", 9)], None, self.AT))
        self.assertIsNone(W.fix_handoff_stalled([c(FAIL, 5), c(W.STALL_MARK + "\nFix-up hand-off stalled", 26)], None, self.AT))

    def test_no_fail_or_a_new_fail_after_a_flag(self):
        self.assertIsNone(W.fix_handoff_stalled([c("In Progress → Review", 1)], None, self.AT))
        self.assertIsNone(W.fix_handoff_stalled([], None, self.AT))
        # flagged once, then a newer FAIL: the newer one is judged on its own
        cs = [c(FAIL, 0), c(W.STALL_MARK, 3), c(FAIL, 8)]
        self.assertEqual(W.fix_handoff_stalled(cs, None, self.AT), T0 + dt.timedelta(minutes=8))

class FixHandoffCheck(unittest.TestCase):
    """Check 2 end to end with a stub gh: one flagged comment on the issue and the PR, guards respected."""
    def setUp(self):
        W._gapper.clear()

    def _run(self, prs, comments):
        gh = FakeGh(prs=prs, comments=comments, assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.fix_handoff_check(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40),
                                    log=lambda s: None)
        return r, gh.posted

    PR = {"number": 1311, "body": "Closes #1309\n\n" + L.DRIVER_MARK, "closingIssuesReferences": [{"number": 1309}],
          "headRefOid": "aaa", "repository": {"name": "cmdemo1-dashboard"}}
    HEADS = {}   # sha -> committer date; default 30 min before T0

    def test_stalled_fail_is_flagged_on_issue_and_pr(self):
        r, posted = self._run([self.PR], [c(FAIL, 5)])
        self.assertEqual(r, "stalled: cmdemo1-dashboard#1309")
        self.assertEqual([n for n, _ in posted], ["1309", "1311"])
        self.assertTrue(all(W.STALL_MARK in b and "PR #1311" in b for _, b in posted))

    def test_non_driver_pr_and_excluded_items_are_left_alone(self):
        r, posted = self._run([dict(self.PR, body="human PR")], [c(FAIL, 5)])
        self.assertEqual((r, posted), ("ok", []))
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {("cmdemo1-dashboard", 1309)}):   # an excluded issue
            self.assertEqual(self._run([self.PR], [c(FAIL, 5)]), ("ok", []))

    def test_live_driver_with_stale_progress_is_not_flagged(self):   # mid-fix / CI wait / review-GPU wait: still running
        gh = FakeGh(prs=[self.PR], comments=[c(FAIL, 5)],
                    assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            states = [("run", {"repo": "cmdemo1-dashboard", "issue": 1309, "pid": os.getpid(), "stage": "ci",
                               "progress_at": (T0 - dt.timedelta(minutes=60)).isoformat()})]
            with mock.patch.object(L, "all_states", lambda: states):
                r = W.fix_handoff_check(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=lambda s: None)
        self.assertEqual((r, gh.posted), ("ok", []))
        self.assertTrue(W.driver_alive(states, L.Item("cmdemo1-dashboard", 1309)))
        self.assertFalse(W.driver_alive([("run", dict(states[0][1], pid=2 ** 22))], L.Item("cmdemo1-dashboard", 1309)))

    def test_cross_repo_closing_issue_is_ignored(self):
        pr = dict(self.PR, closingIssuesReferences=[{"number": 1309, "repository": {"name": "cmdemo1-workorders"}}])
        self.assertEqual(self._run([pr], [c(FAIL, 5)]), ("ok", []))

    def test_one_bad_comment_response_does_not_hide_the_others(self):
        logs = []
        gh = FakeGh(prs=[self.PR, dict(self.PR, number=1400, closingIssuesReferences=[{"number": 1398}])],
                    comments=[c(FAIL, 5)], bad_comment_for={'1309'},
                    assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.fix_handoff_check(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=logs.append)
        self.assertEqual(r, "stalled: cmdemo1-dashboard#1398")
        self.assertTrue(any("PR #1311 skipped" in l for l in logs))

    def test_fixed_pr_is_not_flagged(self):
        gh = FakeGh(prs=[dict(self.PR, headRefOid="bbb")], comments=[c(FAIL, 5)],
                    heads={"bbb": (T0 + dt.timedelta(minutes=10)).isoformat().replace("+00:00", "Z")},
                    assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.fix_handoff_check(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=lambda s: None)
        self.assertEqual((r, gh.posted), ("ok", []))

    def test_failed_pr_list_is_in_the_result(self):
        gh = FakeGh(fail_pr_list=True, assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.fix_handoff_check(repos=("cmdemo1-dashboard",), gh=gh, clock=lambda: T0, log=lambda s: None)
        self.assertEqual(r, "ok; list failed: cmdemo1-dashboard")

class SharedEntry(unittest.TestCase):
    def test_cli_run_entry_calls_run_checks_once_with_the_defaults(self):
        calls = []
        with fake_modules({(W, "run_checks"): lambda **kw: (calls.append(kw), [("gpu_health_check", "ok")])[1]}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(W.main(["run"]), 0)
            self.assertEqual(calls, [{}])                   # 'run' calls run_checks once, with the defaults
            self.assertEqual(json.loads(out.getvalue()), [["gpu_health_check", "ok"]])

    def test_cli_help_works(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as e:
                W.main(["--help"])
        self.assertEqual(e.exception.code, 0)
        self.assertIn("usage:", out.getvalue())

    def test_registry_lists_the_registered_checks(self):
        self.assertEqual([c.__name__ for c in W.CHECKS],
                         ["gpu_health_check", "fix_handoff_check", "red_main_check", "bot_enhancements_check"])   # check 3 runs via own_prs=True only

class ExitHook(unittest.TestCase):
    """The driver's exit hook (item_loop.watchdog_exit): run_checks runs exactly once when a driver run
    ends (done, blocked or error); a failing run_checks is logged in driver.log and never changes the
    driver's end status or swallows the driver's own exception."""

    PLAN = {"repo": "cmdemo1-workorders", "issue": 40, "branch": "cm-ai-ops-bot/40-x", "files": ["src/A.cs"],
            "criteria": [{"text": "A works", "evidence_cmd": "dotnet test --filter A"}],
            "tasks": [{"name": "t1", "prompt": "Write test A"}], "verify_cmd": "dotnet build", "pr_title": "A"}

    @contextlib.contextmanager
    def _env(self, h, issue, end, failing=False):
        """A dry-run driver under the temp home h, ending at `end` ("done", "blocked" or "raise"), with the watchdog's
        run_checks replaced by a stub that records its calls (and fails when `failing`); yields (driver, calls).
        fake_modules puts L.HOME and watchdog.run_checks back when the block ends, so no test leaves the watchdog
        patched for the next one and no test has to remember the restore order (#940)."""
        calls = []
        def rc(**kw):
            calls.append(kw)
            if failing: raise RuntimeError("checks down")
            return [("gpu_health_check", "ok")]
        with fake_modules({(L, "HOME"): h, (W, "run_checks"): rc}):
            d = L.Driver(self.PLAN["repo"], issue, dry_run=True)
            with open(os.path.join(d.run_dir, "plan.json"), "w") as f:
                json.dump(self.PLAN, f)
            d.sh = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "ok", "")
            if end == "raise":
                d.st_gpu = lambda: (_ for _ in ()).throw(RuntimeError("driver boom"))
            else:
                d.st_gpu = lambda: d.save(stage=end, **({"resume_stage": "ci"} if end == "blocked" else {}))
            yield d, calls

    def test_run_checks_once_when_done(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 40, "done") as (d, calls):
            d.run()
        self.assertEqual(d.s["status"], "done")
        self.assertEqual(len(calls), 1)                   # the exit hook ran run_checks exactly once
        self.assertIs(calls[0]["log"].__self__, d)        # called with the driver's own log

    def test_run_checks_once_when_blocked_and_hold_returns_false(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 41, "blocked") as (d, calls):
            d.run()
        self.assertEqual(d.s["status"], "blocked")
        self.assertFalse(d.hold_blocked())               # the blocker holds: no resume, the run ends blocked
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["log"].__self__, d)

    def test_run_checks_once_when_driver_raises(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 42, "raise") as (d, calls):
            with self.assertRaises(RuntimeError) as e:
                d.run()
            self.assertEqual(str(e.exception), "driver boom")   # the original driver exception is re-raised
        self.assertEqual((d.s["status"], d.s["error"]), ("error", "driver boom"))
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["log"].__self__, d)

    def test_failing_run_checks_is_logged_and_does_not_change_end_status(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 43, "done", failing=True) as (d, calls):
            d.run()                                   # the hook failure never escapes Driver.run
            with open(os.path.join(d.run_dir, "driver.log")) as f:
                log = f.read()
            self.assertIn("watchdog exit hook failed: checks down", log)
        self.assertEqual(d.s["status"], "done")          # the run still ends with the same status
        self.assertEqual(len(calls), 1)

    def test_import_failure_never_raises_out_of_the_done_path(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 45, "done") as (d, calls):
            with mock.patch.dict(sys.modules, {"watchdog": None}):    # `import watchdog` raises
                d.run()                                               # the hook swallows it; the run ends done
            with open(os.path.join(d.run_dir, "driver.log")) as f:
                log = f.read()
            self.assertIn("watchdog exit hook failed", log)
        self.assertEqual(d.s["status"], "done")
        self.assertEqual(calls, [])

    def test_import_failure_does_not_replace_the_driver_exception(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 46, "raise") as (d, calls):
            with mock.patch.dict(sys.modules, {"watchdog": None}):
                with self.assertRaises(RuntimeError) as e:
                    d.run()
            self.assertEqual(str(e.exception), "driver boom")   # still the original driver exception
        self.assertEqual(d.s["status"], "error")
        self.assertEqual(calls, [])

    def test_hook_never_raises_even_when_logging_fails(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 47, "done", failing=True) as (d, calls):
            real = d.log
            def log(line):
                if "watchdog exit hook" in line: raise IOError("driver.log is closed")
                real(line)
            d.log = log
            d.run()                                   # the failed log line never escapes Driver.run
        self.assertEqual(d.s["status"], "done")
        self.assertEqual(len(calls), 1)

    def test_failing_run_checks_never_swallows_the_driver_exception(self):
        with tempfile.TemporaryDirectory() as h, self._env(h, 44, "raise", failing=True) as (d, calls):
            with self.assertRaises(RuntimeError) as e:
                d.run()
            self.assertEqual(str(e.exception), "driver boom")   # still the original driver exception
            with open(os.path.join(d.run_dir, "driver.log")) as f:
                log = f.read()
            self.assertIn("driver error: driver boom", log)
            self.assertIn("watchdog exit hook failed: checks down", log)
        self.assertEqual(d.s["status"], "error")
        self.assertEqual(len(calls), 1)

class SharedScrubImport(unittest.TestCase):
    """#931: the watchdog reaches the shared scrub rule set directly (watchdog -> scrub): the module-level
    scrub is the leaf function itself, no delegating wrapper, and it redacts exactly as the driver's does."""

    def test_watchdog_binds_the_leaf_scrub_function(self):
        import importlib
        scrub = importlib.import_module("scrub")
        self.assertIs(W.scrub, scrub.scrub, "the watchdog must scrub through the shared rule set itself, not a wrapper")
        self.assertIs(W.scrub, L.scrub, "...and it is still the one rule set the driver re-exports")

    def test_watchdog_source_imports_the_leaf_and_keeps_no_wrapper(self):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchdog.py")
        src = open(p).read()
        self.assertIn("from scrub import scrub", src)
        self.assertNotIn("def scrub(", src)   # the delegating wrapper is gone: the module name binds the leaf function

    def test_scrub_redacts_a_runtime_token_a_local_llm_token_and_a_tunnel_host(self):
        fake = lambda c: "fake" + c * 12   # built at run time so the secret scan sees no literal
        env = {"LOCAL_LLM_OBS_TOKEN": fake("o"), "LOCAL_LLM_TS3_TOKEN": fake("t")}
        old = {k: os.environ.get(k) for k in env}; os.environ.update(env)
        try:
            out = W.scrub(f"a {fake('o')} b {fake('t')} c https://pro5000.clearmeasure.ai/v1/models")
            for v in env.values(): self.assertNotIn(v, out)   # the LOCAL_LLM_*_TOKEN values are redacted
            self.assertNotIn("pro5000.clearmeasure.ai", out)  # and the tunnel hostname
            self.assertIn("[redacted]", out)
        finally:
            for k, v in old.items():
                if v is None: os.environ.pop(k, None)
                else: os.environ[k] = v
        tok = "ghp_" + "k" * 30   # a runtime-built token value
        out = W.scrub(f"x {tok} y")
        self.assertNotIn(tok, out); self.assertIn("[redacted]", out)


# ---------------------------------------------------------------- check 3: own green, mergeable, unmerged PRs
GREEN_CHECKS = [{"name": "Build result", "bucket": "pass"}, {"name": "secret-scan", "bucket": "pass"}]
HEALTHY = {g: ("HEALTHY", "serves a loaded model (Pi asks for `auto`)") for g in G.GPUS}

class GreenPrHoldRule(unittest.TestCase):
    """Check 3's pure rule: a green, mergeable, unmerged bot PR merges only with no Jeffrey hold and no
    unaddressed Review: FAIL / Blocker: in its journal."""

    def test_clean_journal_is_mergeable(self):
        self.assertIsNone(W.green_pr_hold([c("In Progress → Review", 0), c("Status: no progress", 1)], None))
        self.assertIsNone(W.green_pr_hold([], None))

    def test_jeffrey_hold_is_unconditional(self):
        head = (T0 + dt.timedelta(minutes=50)).isoformat()   # even a commit after it, and a PASS, do not lift it
        h = W.green_pr_hold([c("Not merging until Jeffrey confirms", 5), c("Review: PASS", 10)], head)
        self.assertEqual(h[0], "jeffrey")

    def test_unaddressed_review_fail_holds(self):
        self.assertEqual(W.green_pr_hold([c(FAIL, 5)], (T0 + dt.timedelta(minutes=1)).isoformat())[0], "fail")   # commit predates the FAIL

    def test_unaddressed_blocker_holds(self):
        self.assertEqual(W.green_pr_hold([c("Blocker: needs Jeffrey. The Pi driver stopped.", 5)], None)[0], "blocker")

    def test_a_commit_after_the_hold_clears_it(self):
        self.assertIsNone(W.green_pr_hold([c(FAIL, 5)], (T0 + dt.timedelta(minutes=12)).isoformat()))
        self.assertIsNone(W.green_pr_hold([c("Blocker: needs Jeffrey.", 5)], (T0 + dt.timedelta(minutes=9)).isoformat()))

    def test_a_pass_comment_after_the_fail_clears_it(self):
        self.assertIsNone(W.green_pr_hold([c(FAIL, 5), c("Review: PASS", 9)], None))

    def test_the_latest_hold_is_the_one_judged(self):
        # an old addressed FAIL, then a fresh unaddressed Blocker: the Blocker holds
        self.assertEqual(W.green_pr_hold([c(FAIL, 0), c("Review: PASS", 2), c("Blocker: needs Jeffrey.", 8)], None)[0], "blocker")

class OwnGreenPrsCheck(unittest.TestCase):
    """Check 3 end to end with a stub gh, a fake health and a fake review: a green, mergeable, unmerged
    cm-ai-ops-bot PR is reviewed on a non-author GPU and squash-merged with --match-head-commit (never
    --delete-branch) only on PASS; the no-op cases act on nothing and post no comment."""

    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456", "mergeable": "MERGEABLE",
          "closingIssuesReferences": [{"number": 99}]}

    def setUp(self):
        W._gapper.clear()

    def _run(self, prs, comments, checks, review=None, states=None, health=None, logs=None):
        gh = FakeGh(prs=prs, comments=comments, checks=checks)
        reviews = []
        def fake_review(repo, pr, issue, gpu):
            reviews.append((repo, pr, issue, gpu))
            return review(repo, pr, issue, gpu)
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            if states is not None:
                rd = os.path.join(home, "factory-runs", "run1"); os.makedirs(rd)
                with open(os.path.join(rd, "state.json"), "w") as f: json.dump(states, f)
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), gh=gh,
                                      health=lambda: health or dict(HEALTHY), review=fake_review,
                                      clock=lambda: T0, log=logs.append if logs is not None else (lambda s: None))
        return r, gh.posted, gh.merged, reviews

    def test_green_mergeable_bot_pr_is_reviewed_off_author_gpu_and_merged(self):
        def review(repo, pr, issue, gpu):
            self.assertNotIn(gpu, ("pro5000",))   # never the author's GPU
            return L.ReviewVerdict(True, "- No findings.")
        r, posted, merged, reviews = self._run([self.PR], [], GREEN_CHECKS, review=review,
                                               states={"repo": "cmdemo1-workorders", "issue": 99, "gpu": "pro5000",
                                                       "author_gpus": ["pro5000"], "pid": 2 ** 22})
        self.assertEqual(reviews, [("cmdemo1-workorders", 100, 99, "pro6000")])   # the strongest non-author GPU
        self.assertEqual(merged, [L.merge_args("clearmeasure-aisf-sample-apps/cmdemo1-workorders", 100, "abc123def456")])
        self.assertIn("--squash", merged[0]); self.assertIn("--match-head-commit", merged[0])
        self.assertNotIn("--delete-branch", merged[0])
        self.assertIn("PR #100", r)
        self.assertEqual([n for n, _ in posted], ["99", "100"])   # the PASS comment lands on the issue and the PR
        self.assertTrue(all("Review: PASS" in b and "abc123de" in b for _, b in posted))

    def test_review_fail_comments_but_never_merges(self):
        def review(repo, pr, issue, gpu):
            return L.ReviewVerdict(False, "- a real finding")
        r, posted, merged, _ = self._run([self.PR], [], GREEN_CHECKS, review=review)
        self.assertEqual(merged, [])
        self.assertIn("review-fail", r)
        self.assertEqual([n for n, _ in posted], ["99", "100"])
        self.assertTrue(all("Review: FAIL" in b and "a real finding" in b for _, b in posted))

    def test_infra_review_is_a_wait_with_no_comment_and_no_merge(self):
        def review(repo, pr, issue, gpu):
            return L.ReviewVerdict(None, "the review ended with no PASS/FAIL verdict (run result: timeout)")
        r, posted, merged, _ = self._run([self.PR], [], GREEN_CHECKS, review=review)
        self.assertEqual((merged, posted), ([], []))
        self.assertIn("waiting: cmdemo1-workorders PR #100", r)

    def test_human_pr_conflicting_pr_and_red_checks_are_left_alone(self):
        for pr in (dict(self.PR, author={"login": "some-human"}),
                   dict(self.PR, mergeable="CONFLICTING")):
            r, posted, merged, reviews = self._run([pr], [], GREEN_CHECKS)
            self.assertEqual((r, posted, merged, reviews), ("ok", [], [], []))
        r, posted, merged, reviews = self._run([self.PR], [], [{"name": "Build result", "bucket": "fail"}])
        self.assertEqual((r, posted, merged, reviews), ("ok", [], [], []))

    def test_jeffrey_hold_and_unaddressed_fail_skip_the_review(self):
        for comments in ([c("Not merging until Jeffrey confirms", 5)], [c(FAIL, 5)]):   # the head commit is 1 h old
            r, posted, merged, reviews = self._run([self.PR], comments, GREEN_CHECKS)
            self.assertEqual((r, posted, merged, reviews), ("ok", [], [], []))

    def test_live_driver_is_left_alone_progressing_or_not(self):
        # a live driver owns the PR whether it is progressing or just waiting (a GPU / CI / review stall):
        # the watchdog never races it into a merge
        for progress_at in ((T0 - dt.timedelta(seconds=60)).isoformat(), (T0 - dt.timedelta(minutes=60)).isoformat()):
            states = {"repo": "cmdemo1-workorders", "issue": 99, "pid": os.getpid(), "progress_at": progress_at}
            r, posted, merged, reviews = self._run([self.PR], [], GREEN_CHECKS, states=states)
            self.assertEqual((r, posted, merged, reviews), ("ok", [], [], []))
        self.assertTrue(W.driver_alive([("run", {"repo": "cmdemo1-workorders", "issue": 99, "pid": os.getpid()})],
                                       L.Item("cmdemo1-workorders", 99)))
        self.assertFalse(W.driver_alive([("run", {"repo": "cmdemo1-workorders", "issue": 99, "pid": 2 ** 22})],
                                        L.Item("cmdemo1-workorders", 99)))

    def test_workorders_pr_1918_is_never_reviewed_or_merged(self):
        pr = dict(self.PR, number=1918, closingIssuesReferences=[{"number": 1917}])
        def review(repo, p, issue, gpu):
            raise AssertionError("PR 1918 must never be reviewed for a merge")
        r, posted, merged, reviews = self._run([pr], [], GREEN_CHECKS, review=review)
        self.assertEqual((r, posted, merged, reviews), ("ok", [], [], []))

    def test_no_non_author_gpu_free_is_a_wait_with_no_comment(self):
        def review(repo, pr, issue, gpu):
            raise AssertionError("no review expected: no non-author GPU is free")
        h = {g: ("HEALTHY" if g in ("pro5000", "pro6000") else "UNREACHABLE", "x") for g in G.GPUS}
        # the author owns pro5000 + pro6000 (the only healthy GPUs): every reviewer candidate is excluded
        r, posted, merged, reviews = self._run([self.PR], [], GREEN_CHECKS, review=review, health=h,
                                               states={"repo": "cmdemo1-workorders", "issue": 99, "gpu": "pro5000",
                                                       "author_gpus": ["pro6000"], "pid": 2 ** 22})
        self.assertIn("waiting: cmdemo1-workorders PR #100", r)
        self.assertEqual((posted, merged, reviews), ([], [], []))

    def test_one_bad_pr_does_not_hide_the_others(self):
        bad = dict(self.PR, number=200, closingIssuesReferences=[{"number": 199}])
        def review(repo, pr, issue, gpu):
            return L.ReviewVerdict(True, "- No findings.")
        logs = []
        gh = FakeGh(prs=[bad, self.PR], checks=GREEN_CHECKS, bad_checks_for={'200'})
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), gh=gh, health=lambda: dict(HEALTHY),
                                      review=review, clock=lambda: T0, log=logs.append)
        self.assertEqual(gh.merged, [L.merge_args("clearmeasure-aisf-sample-apps/cmdemo1-workorders", 100, "abc123def456")])
        self.assertTrue(any("PR #200 skipped" in l for l in logs))
        self.assertIn("PR #100", r)

    def test_failed_pr_list_is_in_the_result(self):
        gh = FakeGh(fail_pr_list=True)
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), gh=gh, health=lambda: dict(HEALTHY),
                                      review=lambda *a: None, clock=lambda: T0, log=lambda s: None)
        self.assertEqual(r, "ok; list failed: cmdemo1-workorders")

class OwnGreenPrsEntry(unittest.TestCase):
    """Check 3's wiring: run_checks(own_prs=True) and the `run-own-prs` CLI run the full set (the driver-exit
    hook's); the default run_checks() and `run` keep the registered checks only."""

    def test_run_checks_own_prs_runs_check_3_after_the_registered_checks(self):
        seen = []
        def fake(**kw): seen.append("own"); return "ok"
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home, (W, "own_green_prs_check"): fake}):
            r = W.run_checks(gh=no_prs, own_prs=True, log=lambda s: None)
        self.assertEqual([n for n, _ in r], ["gpu_health_check", "fix_handoff_check", "red_main_check",
                                             "bot_enhancements_check", "fake", "own_pr_red_check"])
        self.assertEqual(seen, ["own"])
        self.assertEqual(r[2], ("red_main_check", "ok"))
        self.assertEqual(r[4], ("fake", "ok"))

    def test_default_run_checks_keeps_the_registered_checks_only(self):
        def no_check3(**kw): raise AssertionError("check 3 must not run without own_prs=True")
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home, (W, "own_green_prs_check"): no_check3}):
            r = W.run_checks(gh=no_prs, log=lambda s: None)
        self.assertEqual([n for n, _ in r], ["gpu_health_check", "fix_handoff_check", "red_main_check",
                                             "bot_enhancements_check"])

    def test_cli_run_own_prs_passes_the_flag(self):
        calls = []
        with fake_modules({(W, "run_checks"): lambda **kw: (calls.append(kw), [["own_green_prs_check", "ok"]])[1]}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(W.main(["run-own-prs"]), 0)
        self.assertEqual(calls, [{"own_prs": True}])

    def test_exit_hook_runs_the_full_set(self):
        """item_loop.watchdog_exit passes own_prs=True: the driver-exit hook gets check 3 with the rest."""
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "item_loop.py")).read()
        self.assertIn("watchdog.run_checks(log=drv.log, own_prs=True)", src)

class OwnPrGuardsDecomposition(unittest.TestCase):
    """Pins the decomposition of watchdog._own_pr into the _own_pr_guards helper, the checks_green helper,
    and the module-level FAIL / PASS comment-body formatters. These tests may fail until the code task lands."""

    REPO = "cmdemo1-workorders"
    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}
    LIVE_STATES = [("run", {"repo": REPO, "issue": 99, "pid": os.getpid(), "stage": "implement",
                             "progress_at": L.now().isoformat()})]

    def test_own_pr_guards_returns_none_for_each_guard_and_issue_when_all_pass(self):
        # human-authored PR
        self.assertIsNone(W._own_pr_guards(self.REPO, dict(self.PR, author={"login": "some-human"}), []))
        # CONFLICTING mergeable PR
        self.assertIsNone(W._own_pr_guards(self.REPO, dict(self.PR, mergeable="CONFLICTING"), []))
        # excluded PR number
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 100)}):
            self.assertIsNone(W._own_pr_guards(self.REPO, self.PR, []))
        # excluded closing issue
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 99)}):
            self.assertIsNone(W._own_pr_guards(self.REPO, self.PR, []))
        # closing issue with a live driver
        self.assertIsNone(W._own_pr_guards(self.REPO, self.PR, self.LIVE_STATES))
        # all guards pass: returns the same-repo closing issue number
        self.assertEqual(W._own_pr_guards(self.REPO, self.PR, []), 99)
        # all guards pass, but the PR closes no same-repo issue: returns None
        pr_no_issue = dict(self.PR, closingIssuesReferences=[])
        self.assertIsNone(W._own_pr_guards(self.REPO, pr_no_issue, []))
        # require_wip: a WIP-full repo with a closing issue fails the guard (returns None)
        wip_states = [(f"r{i}", {"repo": self.REPO, "issue": i, "stage": "implement",
                                 "pid": os.getpid(), "progress_at": L.now().isoformat()}) for i in range(3)]
        self.assertIsNone(W._own_pr_guards(self.REPO, self.PR, wip_states, require_wip=True))

    def test_checks_green_makes_one_gh_json_call_and_returns_mergegate_green(self):
        calls = []
        def fake_gh_json(gh, args, what):
            calls.append((list(args), what))
            return GREEN_CHECKS
        with mock.patch.object(W, "gh_json", fake_gh_json):
            self.assertTrue(W.checks_green(self.REPO, self.PR, gh=lambda a: None))
        self.assertEqual(len(calls), 1)
        self.assertIn("pr", calls[0][0])
        self.assertIn("checks", calls[0][0])
        # not green: a red required check
        def fake_gh_json_red(gh, args, what):
            calls.clear()
            calls.append((list(args), what))
            return [{"name": "Build result", "bucket": "fail"}]
        with mock.patch.object(W, "gh_json", fake_gh_json_red):
            self.assertFalse(W.checks_green(self.REPO, self.PR, gh=lambda a: None))
        self.assertEqual(len(calls), 1)

    def test_fail_body_formatter_matches_inline_body(self):
        label = "RTX 5070 Ti"
        findings = "- a finding\n- another finding"
        body = W.fail_body(label, findings)
        self.assertTrue(body.startswith("Review \u2192 In Progress\n\nReview: FAIL (watchdog independent review on the "
                                        + label + ")."))
        self.assertIn(W.scrub(findings)[:3000], body)
        self.assertTrue(body.endswith("The watchdog will not merge this PR until the findings are addressed with a new commit."))
        # byte-identical to what _own_pr_verdict_action builds inline
        expected = (f"Review \u2192 In Progress\n\nReview: FAIL (watchdog independent review on the {label}).\n\n"
                    f"{W.scrub(findings)[:3000]}\n\nThe watchdog will not merge this PR until the findings are "
                    "addressed with a new commit.")
        self.assertEqual(body, expected)

    def test_pass_body_formatter_matches_inline_body(self):
        label = "RTX 5070 Ti"
        pr_number = 100
        head_ref_oid = "abc123def456"
        body = W.pass_body(label, pr_number, head_ref_oid)
        self.assertTrue(body.startswith("Review \u2192 Merged\n\nReview: PASS (watchdog independent review on the "
                                        + label + ")."))
        self.assertIn("PR #100", body)
        self.assertIn("--match-head-commit", body)
        self.assertIn(head_ref_oid[:8], body)
        self.assertTrue(body.endswith("(the branch stays for the record)."))
        # byte-identical to what _own_pr_verdict_action builds inline
        expected = (f"Review \u2192 Merged\n\nReview: PASS (watchdog independent review on the {label}). Squash-merged PR "
                    f"#{pr_number} with --match-head-commit {str(head_ref_oid)[:8]} (the branch stays for the record).")
        self.assertEqual(body, expected)

class OwnPrContextHelpers(unittest.TestCase):
    """Pins the _own_pr_context(repo, pr, states) helper: it returns the (issue, skip_reason) pair the guards
    produce for one open PR -- (issue_number, None) when every guard passes and the PR closes a same-repo issue,
    (None, 'not-bot') / (None, 'excluded-pr') / (None, 'excluded-issue') / (None, 'driver-alive') for the failed
    guard, and (None, None) when every guard passes but the PR closes no same-repo issue (the pass-with-no-issue
    case _own_pr_guards continues with). These tests may fail until the code task lands."""

    REPO = "cmdemo1-workorders"
    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}

    def test_bot_pr_with_same_repo_issue_all_guards_pass(self):
        states = [("run", {"repo": self.REPO, "issue": 7, "pid": 2 ** 22, "stage": "implement",
                           "progress_at": L.now().isoformat()})]
        self.assertEqual(W._own_pr_context(self.REPO, self.PR, states), (99, None))

    def test_non_bot_author_returns_skip(self):
        self.assertEqual(W._own_pr_context(self.REPO, dict(self.PR, author={"login": "some-human"}), []),
                         (None, "not-bot"))

    def test_excluded_pr_returns_skip(self):
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 100)}):
            self.assertEqual(W._own_pr_context(self.REPO, self.PR, []), (None, "excluded-pr"))

    def test_excluded_issue_returns_skip(self):
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 99)}):
            self.assertEqual(W._own_pr_context(self.REPO, self.PR, []), (None, "excluded-issue"))

    def test_driver_alive_returns_skip(self):
        states = [("run", {"repo": self.REPO, "issue": 99, "pid": os.getpid(), "stage": "implement",
                           "progress_at": L.now().isoformat()})]
        self.assertEqual(W._own_pr_context(self.REPO, self.PR, states), (None, "driver-alive"))

    def test_bot_pr_no_same_repo_issue_returns_none_issue(self):
        pr_no_issue = dict(self.PR, closingIssuesReferences=[])
        self.assertEqual(W._own_pr_context(self.REPO, pr_no_issue, []), (None, None))

class ResultLineHelpers(unittest.TestCase):
    """Pins the _result_line(primary, failed) helper: it builds the result string a check returns, joining a
    non-empty primary (e.g. 'stalled: repo#1' / 'flagged: repo PR #1') with the failed repo lists. An empty or
    None primary yields 'ok'; a non-empty failed list appends '; list failed: <repos>'. These tests may fail
    until the code task lands."""

    def test_result_line_no_primary_no_failed(self):
        self.assertEqual(W._result_line(None, []), 'ok')

    def test_result_line_primary_no_failed(self):
        self.assertEqual(W._result_line('stalled: repo#1', []), 'stalled: repo#1')

    def test_result_line_no_primary_failed(self):
        self.assertEqual(W._result_line(None, ['repo1']), 'ok; list failed: repo1')

    def test_result_line_primary_failed(self):
        self.assertEqual(W._result_line('flagged: repo PR #1', ['repo1', 'repo2']),
                         'flagged: repo PR #1; list failed: repo1, repo2')

    def test_result_line_empty_string_primary(self):
        # empty string is falsy, so 'ok' is used
        self.assertEqual(W._result_line('', ['repo1']), 'ok; list failed: repo1')

class ListOwnPrsHelpers(unittest.TestCase):
    """Tests for the _list_own_prs(repos, gh, log, log_prefix) helper: one `gh pr list` per repo using
    OWN_PR_LIST_FIELDS, returning (prs_by_repo, failed). prs_by_repo maps a repo to its open PRs only for repos
    whose list succeeded; failed lists the repos whose list failed. A failed list is logged
    '<log_prefix> PR list for <repo> failed: <scrubbed error>'. log_prefix (e.g. 'watchdog own-prs:') preserves
    the exact log message format each check uses."""

    REPOS = ("cmdemo1-workorders", "cmdemo1-dashboard")
    LOG_PREFIX = "watchdog own-prs:"

    def _stub(self, prs_by_repo, fail_repos=()):
        """A stub gh (the FakeGh pattern) that records argv and returns canned pr-list responses: a
        CompletedProcess with returncode=0 and stdout=JSON for a repo that succeeds, returncode=1 for a repo in
        fail_repos."""
        calls = []
        def gh(argv):
            calls.append(list(argv))
            repo = argv[argv.index("-R") + 1].split("/")[-1]
            if repo in fail_repos:
                return subprocess.CompletedProcess(argv, 1, "gh: pr list failed", "")
            return subprocess.CompletedProcess(argv, 0, json.dumps(prs_by_repo.get(repo, [])), "")
        gh.calls = calls
        return gh

    def test_list_own_prs_success(self):
        prs = {"cmdemo1-workorders": [{"number": 1}],
               "cmdemo1-dashboard": [{"number": 2}, {"number": 3}]}
        logs = []
        gh = self._stub(prs)
        out, failed = W._list_own_prs(self.REPOS, gh, logs.append, self.LOG_PREFIX)
        self.assertEqual(out, prs)   # prs_by_repo has both repos
        self.assertEqual(failed, [])   # no repo failed

    def test_list_own_prs_one_repo_fails(self):
        prs = {"cmdemo1-workorders": [{"number": 1}], "cmdemo1-dashboard": [{"number": 2}]}
        logs = []
        gh = self._stub(prs, fail_repos=("cmdemo1-dashboard",))
        out, failed = W._list_own_prs(self.REPOS, gh, logs.append, self.LOG_PREFIX)
        self.assertEqual(out, {"cmdemo1-workorders": [{"number": 1}]})   # only the repo that succeeded
        self.assertEqual(failed, ["cmdemo1-dashboard"])   # the failed repo is recorded
        # the log carries the exact '<log_prefix> PR list for <repo> failed:' message format
        self.assertTrue(any(self.LOG_PREFIX + " PR list for cmdemo1-dashboard failed:" in s for s in logs))

    def test_list_own_prs_uses_own_pr_list_fields(self):
        gh = self._stub({"cmdemo1-workorders": [], "cmdemo1-dashboard": []})
        W._list_own_prs(self.REPOS, gh, lambda s: None, self.LOG_PREFIX)
        pr_list_calls = [a for a in gh.calls if a[:2] == ["pr", "list"]]
        self.assertTrue(pr_list_calls)   # at least one pr list call was made
        for argv in pr_list_calls:
            self.assertIn(W.OWN_PR_LIST_FIELDS, argv)   # the argv carries OWN_PR_LIST_FIELDS


class PiReviewDefault(unittest.TestCase):
    """Check 3's default review runner: one run-task on the given (non-author) GPU with the diff in the prompt;
    the record's result and the findings file become the ReviewVerdict pair."""

    def test_fail_reads_the_findings_file_and_keeps_the_diff_in_the_prompt(self):
        def runner(cmd, **kw):
            self.assertEqual(cmd[0], os.path.join(L.HERE, "run-task"))
            self.assertEqual(cmd[cmd.index("--task") + 1], "watchdog-review-cmdemo1-workorders-100")
            self.assertEqual(cmd[cmd.index("--gpu") + 1], "ts3")
            d = cmd[cmd.index("--run-dir") + 1]
            self.assertEqual(cmd[cmd.index("--cwd") + 1], d)
            with open(cmd[cmd.index("--prompt-file") + 1]) as f: prompt = f.read()
            self.assertIn("diff --git a/a b/b", prompt)
            self.assertIn("End your reply with PASS", prompt)
            self.assertIn("the issue body", prompt)
            self.assertIn("the PR body", prompt)
            open(os.path.join(d, "independent-review.md"), "w").write("- a real finding\n")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "FAIL", "gpu": "ts3"}) + "\n", "")
        result, findings = W.pi_review("cmdemo1-workorders", 100, 99, "ts3", gh=FakeGh(), runner=runner)
        v = L.review_verdict(result, findings)
        self.assertTrue(v.is_fail)
        self.assertIn("a real finding", findings)

    def test_pass_with_no_findings_file_is_infra_not_a_code_verdict(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "PASS", "gpu": "obs"}) + "\n", "")
        result, findings = W.pi_review("cmdemo1-workorders", 100, 99, "obs", gh=FakeGh(), runner=runner)
        v = L.review_verdict(result, findings)
        self.assertTrue(v.is_infra)   # PASS with no findings file: the reviewer wrote nothing, not a code verdict
        self.assertFalse(v.is_fail)

    def test_timeout_with_no_issue_is_infra(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "timeout", "gpu": "obs"}) + "\n", "")
        result, findings = W.pi_review("cmdemo1-workorders", 100, None, "obs", gh=FakeGh(diff=""), runner=runner)
        v = L.review_verdict(result, findings)
        self.assertTrue(v.is_infra)
        self.assertFalse(v.is_fail)


# ---------------------------------------------------------------- check 4: idle_decision pure rule
class IdleDecisionRule(unittest.TestCase):
    """Check 4's pure rule: a dead driver whose item has been idle > 90 min is restarted, reassigned or waits.
    Every test passes explicit state, at, up, busy and a fake alive lambda — no disk, no network."""

    T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)

    def _state(self, **kw):
        base = {"repo": "cmdemo1-system", "issue": 999, "status": "running", "pid": 2**22,
                "progress_at": (self.T0 - dt.timedelta(minutes=91)).isoformat(), "gpu": "ts3"}
        base.update(kw)
        return base

    def test_dead_driver_idle_91min_recorded_gpu_up_and_free_returns_resume(self):
        at = self.T0
        st = self._state(progress_at=(at - dt.timedelta(minutes=91)).isoformat(), gpu="ts3")
        up = ["pro5000", "pro6000", "obs", "ts3"]
        busy = []
        alive = lambda pid: False
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("resume", "ts3"))

    def test_dead_driver_idle_89min_returns_leave(self):
        at = self.T0
        st = self._state(progress_at=(at - dt.timedelta(minutes=89)).isoformat())
        up = ["pro5000", "pro6000", "obs", "ts3"]
        busy = []
        alive = lambda pid: False
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("leave", None))

    def test_live_pid_idle_300min_recorded_gpu_down_returns_leave(self):
        at = self.T0
        st = self._state(progress_at=(at - dt.timedelta(minutes=300)).isoformat(), gpu="ts3")
        up = ["pro5000", "pro6000", "obs"]   # ts3 is down
        busy = []
        alive = lambda pid: True   # live driver: never restarted
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("leave", None))

    def test_dead_driver_idle_91min_recorded_gpu_down_other_gpu_free_returns_reassign(self):
        at = self.T0
        st = self._state(progress_at=(at - dt.timedelta(minutes=91)).isoformat(), gpu="ts3")
        up = ["pro5000", "pro6000", "obs"]   # ts3 down; pro5000 is up and free
        busy = []
        alive = lambda pid: False
        # G.pick_gpu("small", up, busy) → first free in PRIORITY order = "pro5000"
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("reassign", "pro5000"))

    def test_dead_driver_idle_91min_recorded_gpu_busy_no_other_free_returns_wait(self):
        at = self.T0
        st = self._state(progress_at=(at - dt.timedelta(minutes=91)).isoformat(), gpu="ts3")
        up = ["pro5000", "pro6000", "obs", "ts3"]   # ts3 up but busy
        busy = ["pro5000", "pro6000", "obs", "ts3"] # everything is busy
        alive = lambda pid: False
        # G.pick_gpu("small", up, busy) → no free GPU → None → wait
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("wait", None))

    def test_excluded_item_returns_leave(self):
        at = self.T0
        st = self._state(repo="cmdemo1-system", issue=652, progress_at=(at - dt.timedelta(minutes=91)).isoformat())
        up = ["pro5000", "pro6000", "obs", "ts3"]
        busy = []
        alive = lambda pid: False
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("leave", None))

    def test_z_suffix_mixed_with_offset_no_exception_newest_used(self):
        at = self.T0
        # last_comment_at is 10 min ago with Z suffix; progress_at is 200 min ago with +00:00
        st = self._state(
            progress_at=(at - dt.timedelta(minutes=200)).isoformat(),          # +00:00 offset
            last_comment_at=(at - dt.timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),  # Z suffix
            gpu="ts3")
        up = ["pro5000", "pro6000", "obs", "ts3"]
        busy = []
        alive = lambda pid: False
        # newest is last_comment_at (10 min ago) < 90 min → leave
        self.assertEqual(W.idle_decision(st, at, up, busy, alive=alive), ("leave", None))

SYS = "cmdemo1-system"
SYS_KEY = "cmdemo1-system main"
SYS_TITLE = "Fix forward: cmdemo1-system main is red"
all_healthy = lambda: {g: ("HEALTHY", "serves a loaded model (Pi asks for `auto`)") for g in G.GPUS}

def run(rid, name, conclusion, status="completed"):
    return {"id": rid, "name": name, "status": status, "conclusion": conclusion}

class FakeGh:
    """ObjectMother gh stub for the watchdog checks: pr list (optionally filtered by the repo-like 4th element),
    pr checks, pr merge, issue comment, issue create (whose body file is read before the check deletes it),
    the api lookups (main's head sha, a sha's committer date, a sha's push runs, an issue's comments, the open
    fix-forward titles (or a failed lookup) and the open enhancement issues for the floor count) and label create;
    plus the review runner's `pr view` / `issue view` / `pr diff`.
    Every call is recorded in self.calls; the comments posted in self.posted, the merges in self.merged, the
    creates in self.creates (with their body files in self.bodies). Any call it does not answer raises.

    Constructor (all keyword, all defaulted): prs, comments, checks, heads (sha -> committer date), titles,
    titles_rc, runs, main_sha, create (exception to raise on `issue create`), fail_pr_list, bad_comment_for
    (issue numbers whose comments lookup returns non-JSON), bad_checks_for (PR numbers whose `pr checks`
    fails), no_comments, assert_pr_list_json, assert_runs_query, pr_body (`pr view` stdout),
    issue_body (`issue view` stdout), diff (`pr diff` stdout)."""

    def __init__(self, prs=None, comments=None, checks=None, heads=None, titles=None, titles_rc=0, runs=None,
                 main_sha=HEAD_SHA, create=None, fail_pr_list=False, bad_comment_for=None, bad_checks_for=None,
                 no_comments=False, assert_pr_list_json=None, assert_runs_query=None,
                 pr_body="the PR body\n", issue_body="the issue body\n", diff="diff --git a/a b/b"):
        self.prs, self.comments, self.checks = list(prs or []), list(comments or []), list(checks or [])
        self.heads, self.titles, self.runs = dict(heads or {}), list(titles or []), list(runs or [])
        self.titles_rc, self.main_sha, self.create = titles_rc, main_sha, create
        self.fail_pr_list, self.no_comments = fail_pr_list, no_comments
        self.bad_comment_for, self.bad_checks_for = set(bad_comment_for or set()), set(bad_checks_for or set())
        self.assert_pr_list_json, self.assert_runs_query = assert_pr_list_json, assert_runs_query
        self.pr_body, self.issue_body, self.diff = pr_body, issue_body, diff
        self.posted = []    # (issue str, body) of each `issue comment` --body-file, in order
        self.merged = []    # args of each `pr merge`, in order
        self.creates = []   # args of each `issue create`, in order
        self.bodies = []    # each `issue create` --body-file content, in creates order (read at call time)
        self.calls = []     # every args handed to the stub

    def __call__(self, args):
        self.calls.append(args)
        ok = lambda out: subprocess.CompletedProcess(args, 0, out, "")
        if args[:2] == ["pr", "view"]: return ok(self.pr_body)
        if args[:2] == ["issue", "view"]: return ok(self.issue_body)
        if args[:2] == ["pr", "diff"]: return ok(self.diff)
        if args[:2] == ["pr", "list"]:
            if self.fail_pr_list: return subprocess.CompletedProcess(args, 1, "gh: pr list failed", "")
            if self.assert_pr_list_json is not None:
                assert args[args.index("--json") + 1] == self.assert_pr_list_json, args
            repo = args[3] if len(args) > 3 and "/" in args[3] else None   # a repo-like 4th element: `gh pr list ORG/REPO ...`
            prs = [p for p in self.prs if repo is None or p.get("repository", {}).get("name", "") in repo]
            return ok(json.dumps(prs))
        if args[:2] == ["pr", "checks"]:
            if args[2] in self.bad_checks_for: return subprocess.CompletedProcess(args, 1, "gh: pr checks failed", "")
            return ok(json.dumps(self.checks))
        if args[:2] == ["pr", "merge"]:
            self.merged.append(args)
            return ok("Merged")
        if args[:2] == ["issue", "comment"]:
            if self.no_comments: raise AssertionError("no comments expected: %s" % (args,))
            with open(args[args.index("--body-file") + 1]) as f: self.posted.append((args[2], f.read()))
            return ok("")
        if args[:2] == ["issue", "create"]:
            if self.create is not None: raise self.create
            with open(args[args.index("--body-file") + 1]) as f: self.bodies.append(f.read())
            self.creates.append(args); self.titles.append(args[args.index("--title") + 1])
            return ok(f"https://github.com/{L.ORG}/{SYS}/issues/9001\n")
        if args[:1] == ["label"]: return ok("")   # file_fix_forward's idempotent `label create`
        if args[:1] == ["api"]:
            url = next((a for a in args[1:] if not a.startswith("-")), "")   # the URL (after --paginate when present)
            if url.endswith("/commits/main"): return ok(self.main_sha + "\n")
            if "/commits/" in url:
                sha = url.rsplit("/", 1)[1]
                return ok(self.heads.get(sha, (T0 - dt.timedelta(minutes=30)).isoformat()) + "\n")
            if "/actions/runs?" in url:
                if self.assert_runs_query is not None: assert self.assert_runs_query in url, url
                return ok(json.dumps(self.runs))
            m = re.search(r"/issues/(\d+)/comments", url)
            if m:
                if m.group(1) in self.bad_comment_for: return ok("gh: warning not json")
                return ok("\n".join(json.dumps(x) for x in self.comments))
            if "/issues?" in url:
                if "labels=fix-forward" in url:
                    if self.titles_rc == 0: return ok(json.dumps(self.titles))
                    return subprocess.CompletedProcess(args, self.titles_rc, "HTTP 502", "")
                # the enhancement floor lookup: ENH_FLOOR open non-PR issues, so check 6 counts at least the floor
                return ok("\n".join(json.dumps({"number": i, "title": "open"}) for i in range(W.ENH_FLOOR)))
        raise AssertionError(args)

no_prs = FakeGh()  # no prs, no comments; ENH_FLOOR open issues for /issues? queries; HEAD_SHA for /commits/main

class RedMainCheck(unittest.TestCase):
    """Check 4 (red_main_check): a red default-branch head (newest run per workflow on the head sha) sets
    `<repo> main` in red.json and files one fix-forward issue; a green head clears it; unknown changes nothing."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory(); self.addCleanup(self.home.cleanup)
        self.swap = fake_modules({(L, "HOME"): self.home.name}); self.swap.__enter__()
        self.addCleanup(self.swap.__exit__, None, None, None)
        self.logs = []

    def check(self, gh, repos=(SYS,)):
        return W.red_main_check(repos=repos, gh=gh, health=all_healthy, log=self.logs.append)

    def test_red_head_sets_the_flag_and_files_one_issue_once(self):
        gh = FakeGh(runs=[run(1, "Build", "success"), run(2, "Integration", "failure")], no_comments=True,
                    assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        sets = []
        real_set = L.red_set
        with fake_modules({(L, "red_set"): lambda k, w: (sets.append(k), real_set(k, w))[1]}):
            self.assertEqual(self.check(gh), "acted: cmdemo1-system flagged, cmdemo1-system filed")
            self.assertEqual(self.check(gh), "ok")   # second run: the flag and the open issue already exist
        self.assertEqual(sets, [SYS_KEY])
        self.assertIn(SYS_KEY, L.red_load())
        self.assertEqual(len(gh.creates), 1)
        a = gh.creates[0]
        self.assertEqual(a[a.index("--title") + 1], SYS_TITLE)
        self.assertEqual(a[a.index("--label") + 1], "fix-forward")
        self.assertEqual(a[a.index("--assignee") + 1], L.BOT)
        self.assertIn("Integration red at `aaaaaaaa`", gh.bodies[0])

    def test_issue_already_open_sets_the_flag_without_a_create(self):
        gh = FakeGh(runs=[run(5, "Build", "failure")], titles=[SYS_TITLE.lower()], no_comments=True,
                    assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        self.assertEqual(self.check(gh), "acted: cmdemo1-system flagged")
        self.assertEqual(gh.creates, [])
        self.assertIn(SYS_KEY, L.red_load())

    def test_failed_then_green_on_the_head_sha_is_green_and_clears_the_flag(self):
        L.red_set(SYS_KEY, "Build red at `bbbbbbbb`")
        gh = FakeGh(runs=[run(7, "Build", "failure"), run(9, "Build", "success"), run(8, "Lint", "skipped")],
                    no_comments=True, assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        self.assertEqual(self.check(gh), "acted: cmdemo1-system cleared")
        self.assertNotIn(SYS_KEY, L.red_load())
        self.assertEqual(gh.creates, [])

    def test_no_runs_or_in_progress_or_cancelled_leaves_the_flag(self):
        L.red_set(SYS_KEY, "Build red at `bbbbbbbb`")
        for runs in ([], [run(3, "Build", None, status="in_progress")], [run(4, "Build", "cancelled")],
                     [run(4, "Build", "success"), run(6, "Deploy", "timed_out")], [run(2, "Build", "action_required")]):
            gh = FakeGh(runs=runs, no_comments=True, assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
            self.assertEqual(self.check(gh), "ok", runs)
            self.assertIn(SYS_KEY, L.red_load())
            self.assertEqual(gh.creates, [])

    def test_failed_issue_lookup_creates_nothing_but_sets_the_flag(self):
        gh = FakeGh(runs=[run(1, "Build", "failure")], titles_rc=1, no_comments=True,
                    assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        self.assertEqual(self.check(gh), "acted: cmdemo1-system flagged")
        self.assertEqual(gh.creates, [])
        self.assertIn(SYS_KEY, L.red_load())
        self.assertTrue(any("open fix-forward lookup failed" in s for s in self.logs))

    def test_issue_create_or_red_set_raising_is_logged_scrubbed_and_never_raised(self):
        secret = "https://fake-pro5000.trycloudflare.com/v1"
        gh = FakeGh(runs=[run(1, "Build", "failure")], create=RuntimeError("create broke at " + secret),
                    no_comments=True, assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        self.assertEqual(self.check(gh), "acted: cmdemo1-system flagged")
        def boom(k, w): raise OSError("disk full near " + secret)
        L.red_clear(SYS_KEY)
        with fake_modules({(L, "red_set"): boom}):
            self.assertEqual(self.check(FakeGh(runs=[run(1, "Build", "failure")], no_comments=True,
                                              assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')), "ok")
        self.assertTrue(any("create broke" in s for s in self.logs))
        self.assertTrue(any("disk full" in s for s in self.logs))
        self.assertNotIn("trycloudflare", "".join(self.logs))

    def test_deploy_flags_are_never_cleared(self):
        L.red_set("dashboard tdd", "dashboard 1.0 unhealthy in tdd")
        L.red_set(SYS_KEY, "Build red at `bbbbbbbb`")
        self.assertEqual(self.check(FakeGh(runs=[run(1, "Build", "success")], no_comments=True,
                                          assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')),
                         "acted: cmdemo1-system cleared")
        self.assertEqual(list(L.red_load()), ["dashboard tdd"])

    def test_red_state_keeps_only_the_newest_run_per_workflow(self):
        self.assertEqual(W.main_state([run(9, "Build", "failure"), run(3, "Build", "success")]), ("red", ["Build"]))
        self.assertEqual(W.main_state([run(3, "Build", "failure"), run(9, "Build", "success")]), ("green", []))
        self.assertEqual(W.main_state([]), ("unknown", []))

    def test_run_checks_with_own_prs_runs_red_main_check(self):
        """Behavioural wiring: the driver-exit hook's call, run_checks(own_prs=True), runs check 4."""
        gh = FakeGh(runs=[run(1, "Build", "failure")], no_comments=True,
                    assert_runs_query='head_sha=' + HEAD_SHA + '&event=push&per_page=50')
        r = W.run_checks(repos=(SYS,), gh=gh, health=all_healthy, log=self.logs.append, own_prs=True)
        self.assertIn(("red_main_check", "acted: cmdemo1-system flagged, cmdemo1-system filed"), r)
        self.assertEqual([n for n, _ in r][-1], "own_pr_red_check")
        self.assertIn(SYS_KEY, L.red_load())
        self.assertEqual(len(gh.creates), 1)


# ---------------------------------------------------------------- check: flag own PRs whose required check is red
RED_CHECKS = [{"name": "Build result", "bucket": "fail", "link": "https://example.com/1"},
              {"name": "secret-scan", "bucket": "pass", "link": "https://example.com/2"}]
GREEN_CHECKS_RED = [{"name": "Build result", "bucket": "pass", "link": "https://example.com/1"},
                    {"name": "secret-scan", "bucket": "pass", "link": "https://example.com/2"}]

class OwnPrRedCheck(unittest.TestCase):
    """own_pr_red_check end to end with a stub gh: a bot PR whose required checks are red gets one flag
    comment per head SHA; guards respected; one bad PR never hides the others; the check never raises."""

    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}

    def setUp(self):
        W._gapper.clear()

    def _run(self, prs, comments, checks, states=None, logs=None):
        gh = FakeGh(prs=prs, comments=comments, checks=checks)
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            if states is not None:
                rd = os.path.join(home, "factory-runs", "run1"); os.makedirs(rd)
                with open(os.path.join(rd, "state.json"), "w") as f: json.dump(states, f)
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",),
                                   gh=gh,
                                   clock=lambda: T0,
                                   log=logs.append if logs is not None else (lambda s: None))
        return r, gh.posted

    def test_red_bot_pr_gets_one_flag_comment(self):
        r, posted = self._run([self.PR], [], RED_CHECKS)
        self.assertEqual(r, "flagged: cmdemo1-workorders PR #100")
        self.assertEqual(len(posted), 1)
        self.assertIn(W.RED_MARK % "abc123def456", posted[0][1])
        self.assertIn("Build result", posted[0][1])
        self.assertIn("The driver should resume this item", posted[0][1])
        self.assertNotIn("resumed", posted[0][1].lower())   # does not claim anything was resumed

    def test_human_pr_is_left_alone(self):
        pr = dict(self.PR, author={"login": "some-human"})
        r, posted = self._run([pr], [], RED_CHECKS)
        self.assertEqual((r, posted), ("ok", []))

    def test_workorders_pr_1918_is_left_alone(self):
        pr = dict(self.PR, number=1918, closingIssuesReferences=[{"number": 1917}])
        r, posted = self._run([pr], [], RED_CHECKS)
        self.assertEqual((r, posted), ("ok", []))

    def test_live_driver_is_left_alone(self):
        states = {"repo": "cmdemo1-workorders", "issue": 99, "pid": os.getpid(),
                  "progress_at": (T0 - dt.timedelta(seconds=60)).isoformat()}
        r, posted = self._run([self.PR], [], RED_CHECKS, states=states)
        self.assertEqual((r, posted), ("ok", []))

    def test_green_pr_is_left_alone(self):
        r, posted = self._run([self.PR], [], GREEN_CHECKS_RED)
        self.assertEqual((r, posted), ("ok", []))

    def test_second_run_on_same_head_adds_no_second_comment(self):
        mark = W.RED_MARK % "abc123def456"
        already_flagged = [c(mark, 1)]
        r, posted = self._run([self.PR], already_flagged, RED_CHECKS)
        self.assertEqual((r, posted), ("ok", []))

    def test_new_head_sha_is_flagged_again(self):
        mark_old = W.RED_MARK % "oldsha000000000000000000000000000000"
        new_head = dict(self.PR, headRefOid="newsha111111111111111111111111111111")
        r, posted = self._run([new_head], [c(mark_old, 1)], RED_CHECKS)
        self.assertEqual(r, "flagged: cmdemo1-workorders PR #100")
        self.assertEqual(len(posted), 1)
        self.assertIn(W.RED_MARK % "newsha111111111111111111111111111111", posted[0][1])

    def test_pr_that_closes_no_issue_is_flagged_without_raising(self):
        pr = dict(self.PR, closingIssuesReferences=[])
        r, posted = self._run([pr], [], RED_CHECKS)
        self.assertEqual(r, "flagged: cmdemo1-workorders PR #100")
        self.assertEqual(len(posted), 1)

    def test_failing_gh_pr_checks_is_logged_and_others_still_processed(self):
        good = dict(self.PR, number=101, closingIssuesReferences=[{"number": 100}])
        bad = dict(self.PR, number=200, closingIssuesReferences=[{"number": 199}])
        logs = []
        gh = FakeGh(prs=[bad, good], checks=RED_CHECKS, bad_checks_for={'200'})
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",), gh=gh, clock=lambda: T0, log=logs.append)
        self.assertIn("PR #101", r)   # the good PR was still flagged
        self.assertTrue(any("PR #200 skipped" in l for l in logs))

    def test_wip_full_repo_is_left_alone(self):
        # 3 live, progressing drivers for cmdemo1-workorders (the WIP cap for that repo)
        live_states = [(f"r{i}", {"repo": "cmdemo1-workorders", "issue": i, "stage": "implement",
                                  "pid": os.getpid(),
                                  "progress_at": (T0 - dt.timedelta(seconds=60)).isoformat()})
                       for i in range(3)]
        with fake_modules({(L, "all_states"): lambda: live_states, (L, "HOME"): "nonexistent"}):
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",),
                                   gh=FakeGh(prs=[self.PR], checks=RED_CHECKS),
                                   clock=lambda: T0, log=lambda s: None)
        self.assertEqual(r, "ok")


# ---------------------------------------------------------------- check 6: bot-enhancements floor
class FakeEnhCli:
    """Scripted fake GitHub CLI runner for bot_enhancements_check: records every argv, answers the open
    enhancement REST lookup (`gh api repos/{ORG}/{repo}/issues?...`) with {number,title} lines per repo, and
    answers `issue create` with a fake number/URL. Project item add/edit calls are recorded and answered ok
    (the check must not use them in the no-op case)."""

    def __init__(self, open_counts):
        # open_counts maps repo -> number of open issues already labelled enhancement+cursor-pi-lane
        self.open_counts = dict(open_counts)
        self.calls = []          # every argv handed to the runner
        self.jq = []             # the --jq value of every `api` call, in call order (the fake never runs jq)
        self.creates = []        # argv of each `issue create`
        self.bodies = []         # the --body-file content of each `issue create`, in creates order (read at call
        # time: the check unlinks the temp body file before the run ends)
        self.urls = []           # the created issue URL each `issue create` was answered with, in creates order
        self.project = []        # argv of each project item add/edit
        self.paginated = []      # the open-enhancement `api` URLs that carried `--paginate`
        self._next = 9000

    def _repo(self, args):
        # the repo the call is about: a `--repo` flag or the `-R` short flag
        for i, a in enumerate(args):
            if a in ("--repo", "-R"):
                return args[i + 1].split("/")[-1]
        return None

    def __call__(self, args):
        self.calls.append(list(args))
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")
        if args[:1] == ["api"]:
            # the open enhancement count lookup: repos/{ORG}/{repo}/issues?state=open&labels=...&assignee=...
            if "--jq" in args:
                self.jq.append(args[args.index("--jq") + 1])
            url = next((a for a in args[1:] if a.startswith("repos/")), args[1] if len(args) > 1 else "")
            m = re.search(r"repos/[^/]+/(cmdemo1-[a-z]+)/issues", url)
            if m:
                # the lookup must not rely on a single page: a repo with more than 100 open issues would
                # otherwise be silently truncated (undercounting the floor and the title dedupe set).
                assert "--paginate" in args, args
                self.paginated.append(url)
            n = self.open_counts.get(m.group(1), 0) if m else 0
            return ok("\n".join(json.dumps({"number": i, "title": "open"}) for i in range(n)))
        if args[:2] == ["issue", "create"]:
            self._next += 1
            repo = self._repo(args)
            self.creates.append(args)
            body = ""
            if "--body-file" in args:
                with open(args[args.index("--body-file") + 1]) as f: body = f.read()
            self.bodies.append(body)
            u = f"https://github.com/{L.ORG}/{repo}/issues/{self._next}"
            self.urls.append(u)
            return ok(u + "\n")
        if args[:2] == ["project-item", "add"] or args[:2] == ["project", "item-add"]:
            self.project.append(args); return ok()
        if args[:2] == ["project-item", "edit"] or args[:2] == ["project", "item-edit"]:
            self.project.append(args); return ok()
        return ok()

class BotEnhancementsCheck(unittest.TestCase):
    """The bot-enhancements floor: the bot keeps at least FLOOR (3) open enhancement issues (labelled
    enhancement+cursor-pi-lane, assigned to the bot) across the repos; a run tops the open count up to the
    floor, capped at SIX issue creates across the whole run, and does nothing (no create, no project item)
    when the floor is already met."""

    def _run(self, cli, now=None):
        logs = []
        swaps = {}
        if now is not None:
            swaps[(L, "now")] = lambda: now
        with fake_modules(swaps):
            r = W.bot_enhancements_check(repos=W.REPOS, gh=cli, health=lambda: dict(HEALTHY),
                                         clock=lambda: now or T0, log=logs.append)
        return r, logs

    def test_files_to_reach_floor(self):
        # one open enhancement issue (cmdemo1-system), none elsewhere: floor 3 minus the 1 already open
        # files exactly two more.
        cli = FakeEnhCli({"cmdemo1-system": 1, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        self.assertEqual(len(cli.creates), 2)   # floor 3 minus the 1 already open

    def test_capped_at_six_per_run(self):
        # zero open everywhere: the run may top up, but never creates more than six issues in one run.
        cli = FakeEnhCli({"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        self.assertLessEqual(len(cli.creates), 6)

    def test_no_op_at_floor(self):
        # at or above the floor: nothing is created and no project item is added or edited.
        cli = FakeEnhCli({"cmdemo1-system": 3, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        self.assertEqual(cli.creates, [])
        self.assertEqual(cli.project, [])

    def test_filed_issue_shape_and_board_item(self):
        # zero open everywhere: every filed issue carries both labels and the bot assignee, is filed from the pool
        # (its body keeps the matching entry's substantive refactoring research), and each lands on project 679 in
        # Todo: one item-add for that repo/issue, then an item-edit on the Status field.
        cli = FakeEnhCli({"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        self.assertTrue(cli.creates)   # nothing is open and the pool is not empty
        pool = {(repo, title): files for repo, title, files, body in W.ENHANCEMENTS}
        add_kinds = (("project-item", "add"), ("project", "item-add"))
        edit_kinds = (("project-item", "edit"), ("project", "item-edit"))
        adds = [a for a in cli.project if tuple(a[:2]) in add_kinds]
        for args, body, url in zip(cli.creates, cli.bodies, cli.urls):
            self.assertIn("--label", args)
            self.assertIn("enhancement", args)
            self.assertIn("cursor-pi-lane", args)
            self.assertIn("--assignee", args)
            self.assertIn(L.BOT, args)
            self.assertIn("--title", args)
            repo = cli._repo(args)
            files = pool.get((repo, args[args.index("--title") + 1]))
            self.assertIsNotNone(files)   # filed from the pool: (repo, title) matches a pool entry
            self.assertGreaterEqual(L.research_head(body), 0)
            self.assertTrue(L.research_ok(body, files))   # the same validator the driver's research stage uses
            own = [a for a in adds if url in a]           # the board item-add for this repo/issue
            self.assertEqual(len(own), 1)                 # exactly one per filed issue
            self.assertIn("679", own[0])                  # organization project 679
            self.assertIn(L.ORG, own[0])
            i = cli.project.index(own[0])
            edits_after = [a for a in cli.project[i + 1:] if tuple(a[:2]) in edit_kinds]
            self.assertTrue(edits_after)                  # followed by an item-edit
            self.assertTrue(any("--field-id" in e and L.STATUS_FIELD in e
                                and ("Todo" in e or L.STATUS["Todo"] in e) for e in edits_after))

    def test_pool_research_is_substantive(self):
        # the pool is curated: every (repo, title, files, body) entry names files that exist in the repo (all in
        # cmdemo1-system, where factory/, docs/ and scripts/ live) and already carries a substantive refactoring
        # research section, so the pool can never regress to placeholder research.
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")   # the repository root
        for repo, title, files, body in W.ENHANCEMENTS:
            self.assertEqual(repo, "cmdemo1-system")   # the pool's files must be verifiable in this repository
            for f in files:
                self.assertTrue(os.path.exists(os.path.join(root, f)), "pool entry %s names a missing file: %s" % (title, f))
            self.assertTrue(L.research_ok(body, files),
                            "pool entry %s#%s has no substantive refactoring research" % (repo, title))

    def test_idempotent_no_duplicate_titles(self):
        # an open enhancement whose title equals a pool entry's title (in a different case) is not re-filed:
        # the dedupe is case-insensitive, like item_loop.ensure_issue
        repo, title, files, body = W.ENHANCEMENTS[0]
        open_title = title.swapcase()   # the same title, a different case
        counts = {"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0}
        counts[repo] = 1
        inner = FakeEnhCli(counts)
        def cli(args):
            url = next((a for a in args[1:] if a.startswith("repos/")), "")
            if args[:1] == ["api"] and f"/{repo}/issues" in url:
                inner.calls.append(list(args))
                return subprocess.CompletedProcess(args, 0, json.dumps(
                    {"number": 1, "title": open_title}), "")
            return inner(args)
        self._run(cli)
        dups = [a for a in inner.creates if a[a.index("--title") + 1].lower() == title.lower()]
        self.assertEqual(dups, [])                     # the pool entry is not re-filed
        self.assertLessEqual(len(inner.creates), 2)    # the open one counts: at most floor-1 new issues

    def test_alive_progressing_excluded_from_count(self):
        # three open enhancements, one owned by a live, progressing driver (the Guards.test_skips_alive_progressing_items
        # fixture: a live pid with progress within HEARTBEAT_MIN, injected on L.all_states): the check counts two,
        # files one more, and never touches the in-flight item
        at = T0
        in_flight = 1
        states = [("run1", {"repo": "cmdemo1-workorders", "issue": in_flight, "stage": "implement",
                            "pid": os.getpid(),
                            "progress_at": (at - dt.timedelta(seconds=60)).isoformat()})]
        self.assertTrue(W.alive_progressing(states[0][1], at))   # the fixture really is live and progressing
        cli = FakeEnhCli({"cmdemo1-workorders": 3, "cmdemo1-system": 0, "cmdemo1-dashboard": 0})
        with fake_modules({(L, "all_states"): lambda: states, (L, "now"): lambda: at}):
            r = W.bot_enhancements_check(repos=W.REPOS, gh=cli, health=lambda: dict(HEALTHY),
                                         clock=lambda: at, log=lambda s: None)
        self.assertEqual(len(cli.creates), 1)   # 3 open minus the in-flight one: counts 2, files one to the floor
        touched = [a for a in cli.calls if f"issues/{in_flight}" in " ".join(a)]
        self.assertEqual(touched, [])           # no comment on, create for or board item of the in-flight issue

    def test_gh_failure_is_logged_not_raised(self):
        # an `issue create` that comes back as a non-zero CompletedProcess never raises out of the check: an
        # error line is logged (scrubbed) and the result string notes the failure
        secret = "https://fake-pro5000.trycloudflare.com/v1"
        cli = FakeEnhCli({"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        def gh(args):
            if args[:2] == ["issue", "create"]:
                return subprocess.CompletedProcess(args, 1, "gh: HTTP 500 at " + secret, "")
            return cli(args)
        r, logs = self._run(gh)   # the check did not raise
        self.assertTrue(any("fail" in s.lower() for s in logs))
        self.assertIn("[redacted]", "".join(logs))       # the logged error line is scrubbed
        self.assertNotIn(secret, "".join(logs))
        self.assertNotIn("trycloudflare", "".join(logs))
        self.assertEqual(r, "filed: 0")                  # every create failed: nothing filed, the check did not raise

    def test_open_enhancement_query_uses_parenthesised_select(self):
        # the open-enhancement lookup's --jq must filter non-PR issues with `select(.pull_request == null)`:
        # the unparenthesised `select(.pull_request)==null` parses as `(select(.pull_request)) == null`, emits
        # nothing for every input (the count is always 0 and the title set always empty in production), so the
        # query must carry the parenthesised comparison.
        cli = FakeEnhCli({"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        # the open-enhancement REST lookups are `api` calls on the issues endpoint
        api_calls = [a for a in cli.calls if a[:1] == ["api"]]
        self.assertTrue(api_calls)
        for j in cli.jq:
            self.assertIn("select(.pull_request == null)", j)

    def test_no_comment_without_action(self):
        # at or above the floor (the no-op run) the runner never sees an `issue comment` call - and the check
        # never comments at all, not even in the run where it does file issues
        cli = FakeEnhCli({"cmdemo1-system": 3, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli)
        self.assertEqual([a for a in cli.calls if a[:2] == ["issue", "comment"]], [])
        cli2 = FakeEnhCli({"cmdemo1-system": 0, "cmdemo1-workorders": 0, "cmdemo1-dashboard": 0})
        self._run(cli2)
        self.assertTrue(cli2.creates)   # it did act
        self.assertEqual([a for a in cli2.calls if a[:2] == ["issue", "comment"]], [])


class BotEnhancementsDedupe(unittest.TestCase):
    """Title dedupe in bot_enhancements_check: the open issues' titles (from the same lookup the count uses)
    prevent re-filing a pool entry whose title is already open, and the floor count uses non-PR issues only.
    The fake CLI runner records every argv and answers the open-enhancement `api` lookup by running the call's
    --jq filter against a JSON list of issues with the system `jq` binary, so a precedence bug in the filter
    (e.g. the unparenthesised `select(.pull_request)==null`) is caught. For any other call it returns
    returncode 0 and an issue URL. `L.all_states` is patched to return [] so no driver counts as alive."""

    def _cli(self, issues):
        """A fake CLI runner that records every argv. For the open-enhancement `api` lookup it applies the
        call's --jq filter to `issues` (a list of dicts) with the system jq binary and returns that stdout;
        for any other call it returns returncode 0 and an issue URL."""
        calls = []
        def cli(args):
            calls.append(list(args))
            if args[:1] == ["api"] and "--jq" in args:
                filt = args[args.index("--jq") + 1]
                p = subprocess.run(["jq", "-c", filt], input=json.dumps(issues),
                                   capture_output=True, text=True)
                return subprocess.CompletedProcess(args, p.returncode, p.stdout, p.stderr)
            return subprocess.CompletedProcess(args, 0,
                                               "https://github.com/%s/x/issues/9001\n" % L.ORG, "")
        return cli, calls

    def _run(self, issues):
        cli, calls = self._cli(issues)
        logs = []
        with fake_modules({(L, "all_states"): lambda: []}):
            r = W.bot_enhancements_check(repos=W.REPOS, gh=cli, health=lambda: dict(HEALTHY),
                                         clock=lambda: T0, log=logs.append)
        return r, calls, logs

    def test_pool_title_already_open_is_not_refiled(self):
        # one open non-PR issue whose title matches the first ENHANCEMENTS pool entry, plus two other non-PR
        # issues: the dedupe skips the pool entry, and no `issue create` is issued for it.
        first_title = W.ENHANCEMENTS[0][1]
        issues = [{"number": 1, "title": first_title},
                  {"number": 2, "title": "another unrelated open issue"},
                  {"number": 3, "title": "yet another unrelated open issue"}]
        r, calls, _ = self._run(issues)
        for argv in calls:
            self.assertNotEqual(list(argv[:2]), ["issue", "create"],
                                "pool title %r is already open; no issue create expected" % first_title)

    def test_three_unrelated_open_issues_meet_floor_no_create(self):
        # three open non-PR issues with unrelated titles: count 3 >= ENH_FLOOR, so no create.
        issues = [{"number": 1, "title": "unrelated open issue A"},
                  {"number": 2, "title": "unrelated open issue B"},
                  {"number": 3, "title": "unrelated open issue C"}]
        self.assertLessEqual(W.ENH_FLOOR, 3, "precondition: ENH_FLOOR is at most 3")
        r, calls, _ = self._run(issues)
        self.assertEqual(r, "ok")
        for argv in calls:
            self.assertNotEqual(list(argv[:2]), ["issue", "create"],
                                "floor is met; no issue create expected")

    def test_pr_in_open_list_does_not_break_parse(self):
        # an open list containing one PR (has a pull_request key) and one non-PR issue still parses:
        # returncode handling is unchanged — the check does not raise and the PR is excluded by the jq filter.
        first_title = W.ENHANCEMENTS[0][1]
        issues = [{"number": 1, "title": first_title, "pull_request": {"url": "https://github.com/x/pull/1"}},
                  {"number": 2, "title": "a regular non-PR issue"}]
        r, calls, logs = self._run(issues)
        # the check ran without raising; the PR was filtered out by the --jq (select(.pull_request == null))
        # so only one non-PR issue is counted; no exception path was taken
        self.assertNotEqual(r, None)
        self.assertFalse(any("count failed" in s for s in logs),
                         "the lookup should not have failed: %s" % logs)


class OwnPrRedEntry(unittest.TestCase):
    """Wiring: run_checks(own_prs=True) includes own_pr_red_check; the default does not."""

    def test_run_checks_own_prs_includes_own_pr_red_check(self):
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.run_checks(gh=no_prs, own_prs=True, log=lambda s: None)
        names = [n for n, _ in r]
        self.assertIn("own_pr_red_check", names)
        self.assertIn("own_green_prs_check", names)
        # own_pr_red_check runs after own_green_prs_check
        self.assertGreater(names.index("own_pr_red_check"), names.index("own_green_prs_check"))

    def test_default_run_checks_does_not_include_own_pr_red_check(self):
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            r = W.run_checks(gh=no_prs, log=lambda s: None)
        names = [n for n, _ in r]
        self.assertNotIn("own_pr_red_check", names)
        self.assertNotIn("own_green_prs_check", names)
