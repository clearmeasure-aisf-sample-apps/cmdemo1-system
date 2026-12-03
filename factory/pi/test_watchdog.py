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

def _gap_fixture(t0=T0):
    """Shared gapper-gap fixture: a frozen now=[t0] clock, a sleep that records into sleeps and advances now[0],
    and record/wait bound to W._gapper. Returns (sleeps, now, record, wait)."""
    now = [t0]
    sleeps = []
    def sleep(s):
        sleeps.append(s)
        now[0] = now[0] + dt.timedelta(seconds=s)
    def record(key, clock=lambda: now[0]):
        W._gapper.record(key, clock)
    def wait(key, last=None, clock=lambda: now[0]):
        W._gapper.wait_for_gap(key, last, clock, sleep)
    return sleeps, now, record, wait

class _GapperClean:
    """Shared setUp for the check classes whose tests must start with a clean gapper: the watchdog's own
    comment tracking is per process, so start each test clean."""
    def setUp(self):
        W._gapper.clear()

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

class GhOut(unittest.TestCase):
    """gh_out: the plain-text gh call helper (the rc-check idiom folded out of the inline callers)."""

    def _cp(self, stdout, rc=0):
        return subprocess.CompletedProcess(["gh"], rc, stdout, "")

    def test_returns_stdout_on_zero_rc(self):
        gh = lambda args: self._cp("  hello\n", 0)
        self.assertEqual(W.gh_out(gh, ["api"], "a lookup"), "  hello\n")   # returned verbatim; callers strip

    def test_empty_stdout_reads_as_empty_string(self):
        gh = lambda args: self._cp("", 0)
        self.assertEqual(W.gh_out(gh, ["api"], "a lookup"), "")

    def test_raises_with_stdout_on_non_zero_rc(self):
        gh = lambda args: self._cp("boom output", 1)
        with self.assertRaises(RuntimeError) as ctx:
            W.gh_out(gh, ["api"], "a lookup")
        self.assertEqual(str(ctx.exception), "boom output")

    def test_raises_with_the_complete_what_fallback_when_stdout_is_empty(self):
        gh = lambda args: self._cp("", 1)
        with self.assertRaises(RuntimeError) as ctx:
            W.gh_out(gh, ["api"], "open enhancement issue lookup failed")
        # unlike gh_json, gh_out's `what` is the complete fallback message: no extra " failed" suffix
        self.assertEqual(str(ctx.exception), "open enhancement issue lookup failed")

    def test_bot_enhancement_count_folds_into_gh_out(self):
        """The surviving inline rc-check idiom is gone: a failed open-enhancement lookup raises the same
        RuntimeError as before (behavior unchanged at the folded site)."""
        gh = lambda args: self._cp("", 1)
        with self.assertRaises(RuntimeError) as ctx:
            W.bot_enhancement_count(["cmdemo1-system"], gh, states=[])
        self.assertEqual(str(ctx.exception), "open enhancement issue lookup failed")

    def test_head_runs_keeps_its_prefixed_message(self):
        """head_runs routes its head-commit lookup through gh_out: every failure keeps the 'default-branch
        head lookup failed: ' prefix, also on a non-zero rc with output."""
        for rc, out in ((1, "boom"), (1, ""), (0, "not-a-sha\n")):
            gh = lambda args, rc=rc, out=out: self._cp(out, rc)
            with self.assertRaises(RuntimeError) as ctx:
                W.head_runs("cmdemo1-system", gh)
            self.assertEqual(str(ctx.exception), "default-branch head lookup failed: " + out)

class Comments(_GapperClean, unittest.TestCase):

    def test_no_action_posts_no_comment(self):
        def gh(args): raise AssertionError("a no-op check must not call gh")
        ctx = W.WatchdogContext(gh=gh)
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "", states=[], ctx=ctx))
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-system", 652), "hi", states=[], ctx=ctx))   # excluded item: left alone
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 1672), "hi", states=[], ctx=ctx))

    def test_alive_progressing_item_is_left_alone(self):
        def gh(args): raise AssertionError("must not call gh")
        at = L.now()
        s = {"repo": "cmdemo1-workorders", "issue": 7, "pid": os.getpid(),
             "progress_at": (at - dt.timedelta(seconds=10)).isoformat()}
        ctx = W.WatchdogContext(gh=gh)
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", [("x", s)], ctx=ctx))

    def test_comment_body_is_scrubbed(self):
        url = "https://fake-pro5000.trycloudflare.com/v1"
        gh = FakeGh()
        ctx = W.WatchdogContext(gh=gh)
        out = W.post_comment(L.Item("cmdemo1-workorders", 7), "done with " + url, states=[], ctx=ctx)
        self.assertEqual([b for _, b in gh.posted], [out])
        self.assertNotIn(url, out)
        self.assertNotIn("trycloudflare", out)
        self.assertIn("[redacted]", out)

    def test_actions_are_spaced_at_least_61_s(self):
        """The gapper spaces two comments: it remembers what it posted, so it never needs the item's state."""
        sleeps, now, record, wait = _gap_fixture()
        key = ("cmdemo1-workorders", 7)
        record(key)                                            # action A commented at T0
        now[0] = T0 + dt.timedelta(seconds=10)                 # the check acts again ten seconds later
        wait(key)
        self.assertEqual(sleeps, [51.0])                       # sleeps so action B lands 61 s after action A
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

    def test_two_watchdog_actions_are_spaced_without_any_state(self):
        """The watchdog spaces its own comments: it remembers what it posted, so it never needs the item's state."""
        sleeps, now, record, wait = _gap_fixture()
        key = ("cmdemo1-workorders", 7)
        record(key)                                            # action A commented at T0
        wait(key)
        self.assertEqual(sleeps, [W.COMMENT_GAP_S])            # the second action waited the whole gap on its own
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

class StateLookup(unittest.TestCase):
    """The shared (repo, int(issue)) index over a raw state list: state_for is the one O(1) lookup every check
    uses (driver-alive guard and author-GPU rule). It accepts an L.Item or a plain (repo, issue) tuple and a str
    issue, returning the state dict or {} when the item has no recorded run."""

    def test_returns_the_matching_state(self):
        s = {"repo": "cmdemo1-workorders", "issue": 7, "pid": 123}
        states = [("run", s)]
        self.assertEqual(W.state_for(states, L.Item("cmdemo1-workorders", 7)), s)
        self.assertEqual(W.state_for(states, ("cmdemo1-workorders", 7)), s)   # a plain tuple works too

    def test_returns_empty_dict_for_a_missing_item(self):
        states = [("run", {"repo": "cmdemo1-workorders", "issue": 7, "pid": 123})]
        self.assertEqual(W.state_for(states, L.Item("cmdemo1-workorders", 8)), {})
        self.assertEqual(W.state_for(states, ("cmdemo1-dashboard", 7)), {})

    def test_handles_issue_given_as_a_str(self):
        s = {"repo": "cmdemo1-workorders", "issue": 7, "pid": 123}
        states = [("run", s)]
        self.assertEqual(W.state_for(states, L.Item("cmdemo1-workorders", "7")), s)   # str issue normalizes to int
        self.assertEqual(W.state_for(states, ("cmdemo1-workorders", "7")), s)


class StateForIndex(unittest.TestCase):
    """Pins the (repo, int(issue)) state index the refactor must keep: state_index builds the raw mapping
    (values are the state dicts themselves, not copies; first entry wins on duplicates), and state_for
    accepts an optional prebuilt index=, falling back to building one when it is omitted. These tests may
    fail until the code task lands."""

    def test_state_index_maps_to_the_state_dicts_themselves(self):
        s1 = {"repo": "r", "issue": 7, "gpu": "pro5000"}
        s2 = {"repo": "r", "issue": 8}
        states = [("run1", s1), ("run2", s2)]
        idx = W.state_index(states)
        self.assertEqual(idx, {("r", 7): s1, ("r", 8): s2})
        self.assertIs(idx[("r", 7)], s1)   # the value is the state dict itself, not a copy
        self.assertIs(idx[("r", 8)], s2)

    def test_state_index_is_empty_for_none_and_empty_list(self):
        self.assertEqual(W.state_index(None), {})
        self.assertEqual(W.state_index([]), {})

    def test_state_index_first_entry_wins_on_duplicates(self):
        first = {"repo": "r", "issue": 7, "marker": "first"}
        second = {"repo": "r", "issue": 7, "marker": "second"}
        idx = W.state_index([("a", first), ("b", second)])
        self.assertEqual(idx, {("r", 7): first})
        self.assertIs(idx[("r", 7)], first)   # the FIRST entry's dict wins, matching the old next(...) linear scan

    def test_state_for_with_index_returns_the_same_dict_object(self):
        s1 = {"repo": "r", "issue": 7, "gpu": "pro5000"}
        s2 = {"repo": "r", "issue": 8}
        states = [("run1", s1), ("run2", s2)]
        idx = W.state_index(states)
        self.assertIs(W.state_for(states, L.Item("r", 7), index=idx), s1)   # the very same dict object the scan did
        self.assertEqual(W.state_for(states, L.Item("r", 99), index=idx), {})   # a missing item is {}

    def test_state_for_with_index_accepts_a_str_issue(self):
        s1 = {"repo": "r", "issue": 7}
        states = [("run1", s1)]
        idx = W.state_index(states)
        self.assertIs(W.state_for(states, L.Item("r", "7"), index=idx), s1)   # str issue matches the int-keyed index

    def test_state_for_without_index_is_backward_compatible(self):
        s1 = {"repo": "r", "issue": 7, "gpu": "pro5000"}
        states = [("run1", s1)]
        self.assertIs(W.state_for(states, L.Item("r", 7)), s1)   # index is optional: the scan still finds the same dict


class LatestActivityRule(unittest.TestCase):
    """Pins the contract of W.latest_activity(state): the driver-activity stamp (progress_at preferred, else
    start) parsed from its ISO string, or None when no stamp is present."""

    def test_prefers_progress_at_over_start(self):
        state = {'progress_at': (T0 - dt.timedelta(minutes=5)).isoformat(),
                 'start': (T0 - dt.timedelta(minutes=10)).isoformat()}
        self.assertEqual(W.latest_activity(state), T0 - dt.timedelta(minutes=5))   # progress_at wins
        # progress_at is preferred even when it is OLDER than start (the old inline `progress_at or start` fallback)
        reversed_state = {'progress_at': state['start'], 'start': state['progress_at']}
        self.assertEqual(W.latest_activity(reversed_state), T0 - dt.timedelta(minutes=10))

    def test_returns_progress_at_when_start_absent(self):
        state = {'progress_at': (T0 - dt.timedelta(seconds=30)).isoformat()}
        self.assertEqual(W.latest_activity(state), T0 - dt.timedelta(seconds=30))

    def test_returns_start_when_progress_at_absent(self):
        state = {'start': (T0 - dt.timedelta(minutes=2)).isoformat()}
        self.assertEqual(W.latest_activity(state), T0 - dt.timedelta(minutes=2))

    def test_returns_none_when_neither_key_present(self):
        self.assertIsNone(W.latest_activity({'repo': 'r', 'issue': 1}))

    def test_returns_none_for_none_and_empty_state(self):
        self.assertIsNone(W.latest_activity(None))
        self.assertIsNone(W.latest_activity({}))

    def test_handles_z_suffixed_iso_strings(self):
        state = {'progress_at': '2026-01-01T00:00:00Z'}
        self.assertEqual(W.latest_activity(state),
                         dt.datetime.fromisoformat('2026-01-01T00:00:00Z'.replace('Z', '+00:00')))   # tz-aware, equal to T0

    def test_empty_string_stamps_are_ignored(self):
        self.assertIsNone(W.latest_activity({'progress_at': '', 'start': ''}))

    def test_result_preserves_input_tz_awareness(self):
        # a tz-bearing ISO stamp yields a tz-aware datetime (naive stamps would yield naive datetimes)
        for st in ({'progress_at': (T0 - dt.timedelta(minutes=1)).isoformat()},
                   {'start': (T0 - dt.timedelta(minutes=1)).isoformat()},
                   {'progress_at': '2026-01-01T00:00:00Z'},
                   {'start': '2026-01-01T05:00:00+05:00'}):
            last = W.latest_activity(st)
            self.assertIsNotNone(last)
            self.assertIsNotNone(last.tzinfo)


class CommentGapper(_GapperClean, unittest.TestCase):
    """The gapper's own API: wait_for_gap and record, with clock and sleep passed as call arguments.
    The clock and sleep come from _gap_fixture (record and wait bound to W._gapper) — no W.time patching."""

    def test_first_call_with_no_stamps_sleeps_nothing(self):
        sleeps, now, record, wait = _gap_fixture()
        key = ("cmdemo1-workorders", 7)
        wait(key)
        self.assertEqual(sleeps, [])
        self.assertEqual(now[0], T0)

    def test_second_call_on_same_key_sleeps_exactly_61_minus_elapsed(self):
        sleeps, now, record, wait = _gap_fixture()
        key = ("cmdemo1-workorders", 7)
        record(key)   # records T0
        now[0] = T0 + dt.timedelta(seconds=10)   # 10 s have elapsed since the first comment
        wait(key)
        self.assertEqual(sleeps, [W.COMMENT_GAP_S - 10.0])
        self.assertAlmostEqual(sleeps[0], 51.0)
        self.assertGreaterEqual((now[0] - T0).total_seconds(), W.COMMENT_GAP_S)

    def test_last_driver_stamp_newer_than_gapper_stamp_wins(self):
        """When the driver's last_comment_at is newer than the gapper's own stamp, the wait starts from
        the driver stamp, not the gapper's."""
        # clock is at T0+20 s; the gapper recorded T0; the driver stamped T0+15 s (newer than the gapper)
        sleeps, now, record, wait = _gap_fixture(t0=T0 + dt.timedelta(seconds=20))
        key = ("cmdemo1-workorders", 7)
        record(key, lambda: T0)   # gapper's stamp: T0
        driver_stamp = (T0 + dt.timedelta(seconds=15)).isoformat()   # driver stamp: T0+15 s (newer)
        wait(key, driver_stamp)
        # last = max(T0, T0+15 s) = T0+15 s; elapsed = 20 - 15 = 5 s; wait = 61 - 5 = 56 s
        self.assertEqual(sleeps, [56.0])

    def test_no_sleep_when_gap_already_satisfied(self):
        sleeps, now, record, wait = _gap_fixture(t0=T0 + dt.timedelta(seconds=61))   # clock is exactly 61 s after the gapper's stamp
        key = ("cmdemo1-workorders", 7)
        record(key, lambda: T0)   # gapper's stamp: T0
        wait(key)
        self.assertEqual(sleeps, [])   # wait = 61 - 61 = 0, not > 0, so no sleep
        self.assertEqual(now[0], T0 + dt.timedelta(seconds=61))

    def test_record_only_happens_explicitly_failed_post_records_nothing(self):
        """A failed post_comment (gh returns non-zero) never calls record: the gapper's map stays clean."""
        logs = []
        def gh(args): return subprocess.CompletedProcess(args, 1, "gh: no such issue", "")
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", states=[], ctx=W.WatchdogContext(gh=gh, log=logs.append)))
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
        def boom(repos, ctx, health):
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
        with tempfile.TemporaryDirectory() as home, fake_modules({
                (L, "HOME"): home,
                (L._HEALTH, "now"): lambda: 1e9,
                (L._HEALTH, "health"): no_probe,
                (L._HEALTH, "at"): 1e9,
                (L._HEALTH, "h"): fake,
        }):
            r = W.run_checks(gh=no_prs, log=lambda s: None)   # no health=: the default is the shared cache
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

class CommentValueObject(unittest.TestCase):
    """Pins the Comment value object the comment rules build from a raw [{"body", "created_at"}] journal
    (the element of W._sorted_comments): each entry exposes .body (str) and .at (a tz-aware datetime equal
    to the parsed created_at), entries without a created_at are dropped, and the list is sorted ascending by
    .at; each entry carries the marker predicates is_review_fail / is_heartbeat / is_pass, true iff .body
    startswith W.REVIEW_FAIL_HEAD / startswith any entry of W.QUIET_HEADS / has W.PASS_MARK in .body.
    fix_handoff_stalled and green_pr_hold still accept raw dicts (the exact return values are covered by
    FixHandoffRule / GreenPrHoldRule)."""

    def test_sorted_comments_give_body_str_and_tz_aware_at_in_any_order(self):
        a = c("body a", 10)
        b = c("body b", 1)
        out = W._sorted_comments([a, b])   # any order in, ascending by .at out
        self.assertEqual([o.body for o in out], [b["body"], a["body"]])
        self.assertEqual([o.at for o in out],
                        [dt.datetime.fromisoformat(b["created_at"].replace("Z", "+00:00")),
                         dt.datetime.fromisoformat(a["created_at"].replace("Z", "+00:00"))])
        for o in out:
            self.assertIsInstance(o.body, str)
            self.assertIsInstance(o.at, dt.datetime)
            self.assertIsNotNone(o.at.tzinfo)   # tz-aware: equal to the parsed created_at

    def test_entries_without_created_at_are_dropped(self):
        out = W._sorted_comments([{"body": "no stamp"}, c("kept", 3)])
        self.assertEqual([o.body for o in out], ["kept"])
        self.assertEqual(out[0].at, dt.datetime.fromisoformat(c("kept", 3)["created_at"].replace("Z", "+00:00")))

    def test_marker_predicates(self):
        def is_review_fail(o): return o.body.startswith(W.REVIEW_FAIL_HEAD)
        def is_heartbeat(o): return any(o.body.startswith(h) for h in W.QUIET_HEADS)
        def is_pass(o): return W.PASS_MARK in o.body
        fail = W._sorted_comments([c(FAIL, 5)])[0]
        quiet = W._sorted_comments([c("Status: no progress for 30+ min.", 25)])[0]
        passed = W._sorted_comments([c("Review: PASS", 9)])[0]
        plain = W._sorted_comments([c("In Progress → Review", 0)])[0]
        self.assertTrue(is_review_fail(fail))
        self.assertFalse(is_heartbeat(fail))
        self.assertFalse(is_pass(fail))
        self.assertTrue(is_heartbeat(quiet))
        self.assertFalse(is_review_fail(quiet))
        self.assertFalse(is_pass(quiet))
        self.assertTrue(is_pass(passed))
        self.assertFalse(is_review_fail(passed))
        self.assertFalse(is_heartbeat(passed))
        for o in (plain,):
            self.assertFalse(is_review_fail(o))
            self.assertFalse(is_heartbeat(o))
            self.assertFalse(is_pass(o))

    def test_fix_handoff_stalled_still_accepts_raw_dicts(self):
        """fix_handoff_stalled still accepts raw dicts (the exact return values are covered by FixHandoffRule)."""
        AT = T0 + dt.timedelta(minutes=30)
        self.assertIsNotNone(W.fix_handoff_stalled([c("In Progress → Review", 0), c(FAIL, 5)], None, AT))
        self.assertIsNone(W.fix_handoff_stalled([c(FAIL, 15)], None, AT))
        self.assertIsNotNone(W.fix_handoff_stalled([c(FAIL, 0), c(W.STALL_MARK, 3), c(FAIL, 8)], None, AT))
        self.assertIsNone(W.fix_handoff_stalled([], None, AT))

    def test_green_pr_hold_still_accepts_raw_dicts(self):
        """green_pr_hold still accepts raw dicts (the exact return values are covered by GreenPrHoldRule)."""
        self.assertIsNone(W.green_pr_hold([c("In Progress → Review", 0), c("Status: no progress", 1)], None))
        self.assertIsNone(W.green_pr_hold([], None))
        self.assertEqual(W.green_pr_hold([c("Not merging until Jeffrey confirms", 5), c("Review: PASS", 10)],
                                          (T0 + dt.timedelta(minutes=50)).isoformat())[0], "jeffrey")
        self.assertEqual(W.green_pr_hold([c(FAIL, 5)], (T0 + dt.timedelta(minutes=1)).isoformat())[0], "fail")
        self.assertEqual(W.green_pr_hold([c("Blocker: needs Jeffrey. The Pi driver stopped.", 5)], None)[0], "blocker")
        self.assertIsNone(W.green_pr_hold([c(FAIL, 5), c("Review: PASS", 9)], None))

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

class FixHandoffCheck(_GapperClean, unittest.TestCase):
    """Check 2 end to end with a stub gh: one flagged comment on the issue and the PR, guards respected."""

    def _run(self, prs, comments):
        gh = FakeGh(prs=prs, comments=comments, assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=lambda s: None)
            r = W.fix_handoff_check(ctx=ctx)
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
                ctx = W.WatchdogContext(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=lambda s: None)
                r = W.fix_handoff_check(ctx=ctx)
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
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=logs.append)
            r = W.fix_handoff_check(ctx=ctx)
        self.assertEqual(r, "stalled: cmdemo1-dashboard#1398")
        self.assertTrue(any("PR #1311 skipped" in l for l in logs))

    def test_fixed_pr_is_not_flagged(self):
        gh = FakeGh(prs=[dict(self.PR, headRefOid="bbb")], comments=[c(FAIL, 5)],
                    heads={"bbb": (T0 + dt.timedelta(minutes=10)).isoformat().replace("+00:00", "Z")},
                    assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0 + dt.timedelta(minutes=40), log=lambda s: None)
            r = W.fix_handoff_check(ctx=ctx)
        self.assertEqual((r, gh.posted), ("ok", []))

    def test_failed_pr_list_is_in_the_result(self):
        gh = FakeGh(fail_pr_list=True, assert_pr_list_json='number,body,closingIssuesReferences,headRefOid')
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=lambda s: None)
            r = W.fix_handoff_check(repos=("cmdemo1-dashboard",), ctx=ctx)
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

class OwnGreenPrsCheck(_GapperClean, unittest.TestCase):
    """Check 3 end to end with a stub gh, a fake health and a fake review: a green, mergeable, unmerged
    cm-ai-ops-bot PR is reviewed on a non-author GPU and squash-merged with --match-head-commit (never
    --delete-branch) only on PASS; the no-op cases act on nothing and post no comment."""

    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456", "mergeable": "MERGEABLE",
          "closingIssuesReferences": [{"number": 99}]}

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
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0,
                                   log=logs.append if logs is not None else (lambda s: None))
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), ctx=ctx,
                                      health=lambda: health or dict(HEALTHY), review=fake_review)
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

    def test_driver_alive_is_true_when_any_duplicate_run_has_a_live_pid(self):
        """driver_alive keeps the old "any matching run with a live pid" semantics: a stale leftover run dir that
        sorts first does not hide a live run for the same (repo, issue)."""
        stale = {"repo": "cmdemo1-workorders", "issue": 99, "pid": 2 ** 22}
        live = {"repo": "cmdemo1-workorders", "issue": 99, "pid": os.getpid()}
        item = L.Item("cmdemo1-workorders", 99)
        # stale entry first, live entry second (and reversed): both report alive
        self.assertTrue(W.driver_alive([("stale", stale), ("live", live)], item))
        self.assertTrue(W.driver_alive([("live", live), ("stale", stale)], item))
        # every duplicate dead -> dead
        self.assertFalse(W.driver_alive([("a", stale), ("b", dict(stale, pid=2 ** 23))], item))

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
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=logs.append)
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), ctx=ctx, health=lambda: dict(HEALTHY),
                                      review=review)
        self.assertEqual(gh.merged, [L.merge_args("clearmeasure-aisf-sample-apps/cmdemo1-workorders", 100, "abc123def456")])
        self.assertTrue(any("PR #200 skipped" in l for l in logs))
        self.assertIn("PR #100", r)

    def test_failed_pr_list_is_in_the_result(self):
        gh = FakeGh(fail_pr_list=True)
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=lambda s: None)
            r = W.own_green_prs_check(repos=("cmdemo1-workorders",), ctx=ctx, health=lambda: dict(HEALTHY),
                                      review=lambda *a: None)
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
        calls = []
        def recorder(**kw):
            calls.append(kw)
            return [("gpu_health_check", "ok")]
        logs = []
        drv = type("FakeDriver", (), {"log": logs.append})()
        with fake_modules({(W, "run_checks"): recorder}):
            L.watchdog_exit(drv)
        self.assertEqual(len(calls), 1)   # run_checks ran exactly once
        self.assertEqual(calls[0]["own_prs"], True)
        self.assertIs(calls[0]["log"], drv.log)

class OwnPrGuardsDecomposition(unittest.TestCase):
    """Pins the decomposition of watchdog._own_pr onto the single named guard result W.OwnPrGuardSpec(ok, issue)
    (returned by own_pr_guard_spec) with the check-3-only mergeable guard folded in by _own_pr itself, plus the
    checks_green helper and the module-level FAIL / PASS comment-body formatters (all present in watchdog.py)."""

    REPO = "cmdemo1-workorders"
    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}
    LIVE_STATES = [("run", {"repo": REPO, "issue": 99, "pid": os.getpid(), "stage": "implement",
                             "progress_at": L.now().isoformat()})]

    def _own_pr_returns_none(self, pr, states):
        # _own_pr reads the single named result W.OwnPrGuardSpec(ok, issue) from own_pr_guard_spec and folds in
        # the check-3-only mergeable guard; every guard failure returns None before any gh call, so a bare
        # lambda gh and the given states are enough.
        cctx = W.CheckContext(gh=lambda a: None, clock=lambda: T0, log=lambda s: None, states=states, up={}, busy={})
        return W._own_pr(self.REPO, pr, cctx, None)

    def test_own_pr_consumes_the_unified_spec_with_the_mergeable_guard_folded_in(self):
        # human-authored PR: the author guard fails -> .ok False -> None
        self.assertIsNone(self._own_pr_returns_none(dict(self.PR, author={"login": "some-human"}), []))
        # CONFLICTING mergeable PR: the mergeable guard fails (spec.ok True, but not mergeable) -> None
        self.assertIsNone(self._own_pr_returns_none(dict(self.PR, mergeable="CONFLICTING"), []))
        # excluded PR number -> .ok False -> None
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 100)}):
            self.assertIsNone(self._own_pr_returns_none(self.PR, []))
        # excluded closing issue -> .ok False -> None
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item("cmdemo1-workorders", 99)}):
            self.assertIsNone(self._own_pr_returns_none(self.PR, []))
        # closing issue with a live driver -> .ok False -> None
        self.assertIsNone(self._own_pr_returns_none(self.PR, self.LIVE_STATES))
        # the shared spec itself: all shared guards pass -> .ok True and the issue is carried; a guard-passed PR
        # closing no same-repo issue carries issue=None (the mergeable guard is what _own_pr adds on top)
        spec = W.own_pr_guard_spec(self.REPO, self.PR, [])
        self.assertIsInstance(spec, W.OwnPrGuardSpec)
        self.assertTrue(spec.ok)
        self.assertEqual(spec.issue, 99)
        spec = W.own_pr_guard_spec(self.REPO, dict(self.PR, closingIssuesReferences=[]), [])
        self.assertTrue(spec.ok)
        self.assertIsNone(spec.issue)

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

class OwnPrRedBodyDecomposition(unittest.TestCase):
    """Pins the new W.red_body formatter: red_body(head_ref_oid, names) must be byte-identical to the
    inline body _own_pr_red builds today -- the RED_MARK for the head SHA, the failing required check
    names (", "-joined, or `(none listed)` when no red required check is listed) and the resume hand-off
    line. These tests may fail until the formatter exists (it will be added next)."""

    def test_red_body_formatter_matches_inline_body(self):
        head_ref_oid = "abc123def456"
        names = ["Build result", "secret-scan"]
        body = W.red_body(head_ref_oid, names)
        self.assertTrue(body.startswith(W.RED_MARK % head_ref_oid))
        self.assertIn("Failing required checks: " + ", ".join(names), body)
        self.assertIn("The driver should resume this item at its CI stage (item-loop start --resume) or a human should take the fix over.", body)
        # byte-identical to what _own_pr_red builds inline
        expected = (W.RED_MARK % head_ref_oid + '\n'
                    + 'Failing required checks: ' + (', '.join(names) if names else '(none listed)') + '\n'
                    + 'The driver should resume this item at its CI stage (item-loop start --resume) or a human should take the fix over.')
        self.assertEqual(body, expected)

    def test_red_body_empty_names_lists_none(self):
        head_ref_oid = "a" * 40
        body = W.red_body(head_ref_oid, [])
        self.assertTrue(body.startswith(W.RED_MARK % head_ref_oid))
        self.assertIn("Failing required checks: (none listed)", body)
        # byte-identical to what _own_pr_red builds inline for the empty-names case
        expected = (W.RED_MARK % head_ref_oid + '\n'
                    + 'Failing required checks: (none listed)\n'
                    + 'The driver should resume this item at its CI stage (item-loop start --resume) or a human should take the fix over.')
        self.assertEqual(body, expected)

class OwnPrGuardSpec(unittest.TestCase):
    """Pins the shared own-PR guard specification helper W.own_pr_guard_spec: for one open PR it evaluates
    the shared gh-free guards in order (the PR author must be the bot, the PR or its same-repo closing issue
    not excluded, and no live driver on the closing issue) and returns the single named result
    W.OwnPrGuardSpec(ok, issue) -- .ok True exactly when the shared guards passed, .issue the same-repo
    closing issue number or None (always None when a guard failed). The check-3-only mergeable guard is folded
    in by _own_pr itself (it consumes this spec directly), so it is not part of this shared spec."""

    REPO = "cmdemo1-workorders"
    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}
    LIVE_STATES = [("run", {"repo": REPO, "issue": 99, "pid": os.getpid(), "stage": "implement",
                             "progress_at": L.now().isoformat()})]

    def test_human_authored_pr_fails_the_author_guard(self):
        spec = W.own_pr_guard_spec(self.REPO, dict(self.PR, author={"login": "some-human"}), [])
        self.assertFalse(spec.ok)
        self.assertIsNone(spec.issue)

    def test_excluded_pr_number_or_excluded_closing_issue_fails(self):
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item(self.REPO, self.PR["number"])}):
            spec = W.own_pr_guard_spec(self.REPO, self.PR, [])
        self.assertFalse(spec.ok)   # an excluded PR number
        self.assertIsNone(spec.issue)
        with mock.patch.object(W, "EXCLUDED", W.EXCLUDED | {L.Item(self.REPO, 99)}):
            spec = W.own_pr_guard_spec(self.REPO, self.PR, [])
        self.assertFalse(spec.ok)   # an excluded closing issue
        self.assertIsNone(spec.issue)

    def test_closing_issue_with_a_live_driver_fails(self):
        spec = W.own_pr_guard_spec(self.REPO, self.PR, self.LIVE_STATES)
        self.assertFalse(spec.ok)
        self.assertIsNone(spec.issue)

    def test_bot_pr_closing_a_same_repo_issue_passes_and_returns_the_issue(self):
        spec = W.own_pr_guard_spec(self.REPO, self.PR, [])
        self.assertTrue(spec.ok)
        self.assertEqual(spec.issue, 99)

    def test_bot_pr_closing_no_same_repo_issue_passes_with_issue_none(self):
        pr_no_issue = dict(self.PR, closingIssuesReferences=[])
        spec = W.own_pr_guard_spec(self.REPO, pr_no_issue, [])
        self.assertTrue(spec.ok)
        self.assertIsNone(spec.issue)


class _ReviewPromptHelper(unittest.TestCase):
    """_review_prompt: the full prompt written to tmpdir/prompt.md — header naming L.ORG/repo, the issue section
    only when issue_body is non-empty, the PR body, the diff in a ```diff fence, trunc_note verbatim right after the
    closing fence, and the one-bullet-per-problem instructions naming the findings file. Byte-pinned."""

    def test_full_prompt_byte_identical(self):
        repo, pr = "cmdemo1-workorders", 100
        issue_body, pr_body = "the issue body\n", "the PR body\n"
        diff, trunc_note = "diff --git a/a b/b\n+line", ""
        with tempfile.TemporaryDirectory() as d:
            W._review_prompt(repo, pr, issue_body, pr_body, diff, trunc_note, d)
            with open(os.path.join(d, "prompt.md")) as f:
                got = f.read()
            full = f"{L.ORG}/{repo}"
            out = os.path.join(d, "independent-review.md")
            expected = (f"Independent code review of {full} PR #{pr} (watchdog check 3). You did not write this code. "
                       "Change NO files.\n\n"
                       + (f"The issue:\n{issue_body}\n\n" if issue_body else "")
                       + f"The PR body:\n{pr_body}\n\n"
                       + f"Diff against the default branch:\n```diff\n{diff}\n```"
                       + trunc_note + "\n\n"
                       + "Check: every criterion is met by the code and its tests; tests are real (none skipped, deleted or "
                       "weakened); the repository's AGENTS.md / CLAUDE.md rules hold; the code is easy to read (names, small "
                       "methods, no duplication); no secret, credential or production-setup change. Write one bullet per "
                       f"problem to {out} (or `- No findings.`). End your reply with PASS when there is no blocking problem, "
                       "otherwise FAIL.")
            self.assertEqual(got, expected)

    def test_empty_issue_body_omits_section(self):
        repo, pr = "cmdemo1-workorders", 100
        issue_body, pr_body = "", "the PR body\n"
        diff, trunc_note = "diff --git a/a b/b\n+line", ""
        with tempfile.TemporaryDirectory() as d:
            W._review_prompt(repo, pr, issue_body, pr_body, diff, trunc_note, d)
            with open(os.path.join(d, "prompt.md")) as f:
                got = f.read()
            self.assertNotIn("The issue:", got)
            self.assertIn("The PR body:", got)

    def test_trunc_note_appended_after_diff_fence(self):
        repo, pr = "cmdemo1-workorders", 100
        issue_body, pr_body = "the issue body\n", "the PR body\n"
        diff = "diff --git a/a b/b\n+line"
        trunc_note = ("\nNOTE: the diff above is truncated at REVIEW_DIFF_LIMIT (24000 chars); the cut leaves out: b.py. "
                      "The truncation itself is not a finding.")
        with tempfile.TemporaryDirectory() as d:
            W._review_prompt(repo, pr, issue_body, pr_body, diff, trunc_note, d)
            with open(os.path.join(d, "prompt.md")) as f:
                got = f.read()
            self.assertIn("```" + trunc_note, got)   # the closing fence is immediately followed by the note


class _ParseReviewRecordHelper(unittest.TestCase):
    """W._parse_review_record(stdout): the last valid JSON record dict found by parsing each line of the raw
    stdout string (or None) from the run-task runner call with json.loads, skipping lines that fail with
    ValueError. Returns {} when stdout is None, empty, or no line parses. These tests may fail until the
    helper exists (TDD)."""

    def test_single_valid_line(self):
        stdout = 'foo\n' + json.dumps({'result': 'PASS', 'gpu': 'ts3'}) + '\n'
        self.assertEqual(W._parse_review_record(stdout), {'result': 'PASS', 'gpu': 'ts3'})

    def test_last_valid_line_wins(self):
        first = json.dumps({'result': 'FAIL', 'gpu': 'obs'})
        second = json.dumps({'result': 'PASS', 'gpu': 'ts3'})
        stdout = first + '\n' + second + '\n'
        self.assertEqual(W._parse_review_record(stdout), json.loads(second))

    def test_none_stdout_returns_empty_dict(self):
        self.assertEqual(W._parse_review_record(None), {})

    def test_empty_stdout_returns_empty_dict(self):
        self.assertEqual(W._parse_review_record(''), {})

    def test_all_invalid_lines_returns_empty_dict(self):
        self.assertEqual(W._parse_review_record('not json\nstill not json\n'), {})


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

    def test_json_body_reaches_the_prompt(self):
        """The pr/issue bodies read via `--json body` reach the review prompt (the JSON "body" field, not raw stdout)."""
        prompts = []
        def runner(cmd, **kw):
            prompts.append(open(cmd[cmd.index("--prompt-file") + 1]).read())
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "PASS", "gpu": "ts3"}) + "\n", "")
        gh = FakeGh(pr_body="the PR body from json\n", issue_body="the issue body from json\n", diff="")
        W.pi_review("cmdemo1-workorders", 100, 99, "ts3", gh=gh, runner=runner)
        # the view calls must ask for `--json body` (not, say, a `-q .body` query)
        views = [c for c in gh.calls if c[1] == "view"]   # the two `pr view` / `issue view` calls
        self.assertEqual(len(views), 2)
        for args in views:
            self.assertIn("--json", args)
            self.assertEqual(args[args.index("--json") + 1], "body")
        prompt = prompts[0]
        self.assertIn("the PR body from json", prompt)
        self.assertIn("the issue body from json", prompt)

    def test_error_output_never_reaches_the_prompt(self):
        """A failed pr/issue view (non-zero rc) contributes an empty body; its error output never reaches the prompt."""
        err = "gh: could not resolve pr (token expired: SECRET-TOKEN-VALUE)"
        prompts = []
        def runner(cmd, **kw):
            prompts.append(open(cmd[cmd.index("--prompt-file") + 1]).read())
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "PASS", "gpu": "ts3"}) + "\n", "")
        def gh(args):
            if args[:2] == ["pr", "view"]: return subprocess.CompletedProcess(args, 1, err, "")
            if args[:2] == ["issue", "view"]: return subprocess.CompletedProcess(args, 1, err, "")
            if args[:2] == ["pr", "diff"]: return subprocess.CompletedProcess(args, 0, "", "")
            raise AssertionError("unexpected gh args: %s" % (args,))
        W.pi_review("cmdemo1-workorders", 100, 99, "ts3", gh=gh, runner=runner)
        prompt = prompts[0]
        self.assertNotIn(err, prompt)
        self.assertNotIn("SECRET-TOKEN-VALUE", prompt)

    def test_truncated_diff_names_the_left_out_files(self):
        """When the diff is cut at REVIEW_DIFF_LIMIT, the prompt itself carries a note that the diff is
        truncated at that limit and names the file(s) whose content lies past the cut -- never a file whose
        hunks are fully within the kept prefix."""
        limit = W.REVIEW_DIFF_LIMIT
        # the first file fits entirely in the kept prefix; the cut lands mid-second-file; the third is whole past it
        sec_a = "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+kept line\n" + "x" * (limit // 2)
        sec_b = "diff --git a/b.py b/b.py\n@@ -1 +1 @@\n+" + "y" * (limit // 2)
        sec_c = "diff --git a/c.py b/c.py\n@@ -1 +1 @@\n+gone line\n"
        diff = sec_a + "\n" + sec_b + "\n" + sec_c
        self.assertGreater(len(diff), limit)
        self.assertLess(len(sec_a), limit)   # a.py's section is fully kept
        self.assertGreater(len(sec_a) + 1 + len(sec_b), limit)   # the cut is mid-second-file
        prompts = []
        def runner(cmd, **kw):
            prompts.append(open(cmd[cmd.index("--prompt-file") + 1]).read())
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "PASS", "gpu": "ts3"}) + "\n", "")
        W.pi_review("cmdemo1-workorders", 100, 99, "ts3", gh=FakeGh(diff=diff), runner=runner)
        prompt = prompts[0]
        self.assertIn("truncat", prompt.lower())   # the prompt says the diff is truncated
        self.assertIn(str(limit), prompt)          # ... at REVIEW_DIFF_LIMIT
        # the kept prefix names a.py in the diff itself, so judge the note's line, not the whole prompt
        note = "\n".join(l for l in prompt.splitlines() if "truncat" in l.lower())
        self.assertIn("b.py", note)   # its content lies past the cut
        self.assertIn("c.py", note)   # entirely past the cut
        self.assertNotIn("a.py", note)   # its hunks are fully within the kept prefix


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
        if args[:2] == ["pr", "view"]: return ok(json.dumps({"body": self.pr_body}))
        if args[:2] == ["issue", "view"]: return ok(json.dumps({"body": self.issue_body}))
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
        ctx = W.WatchdogContext(gh=gh, log=self.logs.append)
        return W.red_main_check(repos=repos, ctx=ctx, health=all_healthy)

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

class OwnPrRedCheck(_GapperClean, unittest.TestCase):
    """own_pr_red_check end to end with a stub gh: a bot PR whose required checks are red gets one flag
    comment per head SHA; guards respected; one bad PR never hides the others; the check never raises."""

    PR = {"number": 100, "author": {"login": L.BOT}, "headRefOid": "abc123def456",
          "mergeable": "MERGEABLE", "closingIssuesReferences": [{"number": 99}]}

    def _run(self, prs, comments, checks, states=None, logs=None):
        gh = FakeGh(prs=prs, comments=comments, checks=checks)
        with tempfile.TemporaryDirectory() as home, fake_modules({(L, "HOME"): home}):
            if states is not None:
                rd = os.path.join(home, "factory-runs", "run1"); os.makedirs(rd)
                with open(os.path.join(rd, "state.json"), "w") as f: json.dump(states, f)
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0,
                                   log=logs.append if logs is not None else (lambda s: None))
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",), ctx=ctx)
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
            ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=logs.append)
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",), ctx=ctx)
        self.assertIn("PR #101", r)   # the good PR was still flagged
        self.assertTrue(any("PR #200 skipped" in l for l in logs))

    def test_wip_full_repo_is_left_alone(self):
        # 3 live, progressing drivers for cmdemo1-workorders (the WIP cap for that repo)
        live_states = [(f"r{i}", {"repo": "cmdemo1-workorders", "issue": i, "stage": "implement",
                                  "pid": os.getpid(),
                                  "progress_at": (T0 - dt.timedelta(seconds=60)).isoformat()})
                       for i in range(3)]
        with fake_modules({(L, "all_states"): lambda: live_states, (L, "HOME"): "nonexistent"}):
            ctx = W.WatchdogContext(gh=FakeGh(prs=[self.PR], checks=RED_CHECKS),
                                   clock=lambda: T0, log=lambda s: None)
            r = W.own_pr_red_check(repos=("cmdemo1-workorders",), ctx=ctx)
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
            ctx = W.WatchdogContext(gh=cli, clock=lambda: now or T0, log=logs.append)
            r = W.bot_enhancements_check(repos=W.REPOS, ctx=ctx, health=lambda: dict(HEALTHY))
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
        pool = {(e.repo, e.title): e.files for e in W.ENHANCEMENTS}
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
        for e in W.ENHANCEMENTS:
            self.assertEqual(e.repo, "cmdemo1-system")   # the pool's files must be verifiable in this repository
            for f in e.files:
                self.assertTrue(os.path.exists(os.path.join(root, f)), "pool entry %s names a missing file: %s" % (e.title, f))
            self.assertTrue(L.research_ok(e.body, e.files),
                            "pool entry %s#%s has no substantive refactoring research" % (e.repo, e.title))

    def test_idempotent_no_duplicate_titles(self):
        # an open enhancement whose title equals a pool entry's title (in a different case) is not re-filed:
        # the dedupe is case-insensitive, like item_loop.ensure_issue
        first = W.ENHANCEMENTS[0]
        repo, title = first.repo, first.title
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
            ctx = W.WatchdogContext(gh=cli, clock=lambda: at, log=lambda s: None)
            r = W.bot_enhancements_check(repos=W.REPOS, ctx=ctx, health=lambda: dict(HEALTHY))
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
            ctx = W.WatchdogContext(gh=cli, clock=lambda: T0, log=logs.append)
            r = W.bot_enhancements_check(repos=W.REPOS, ctx=ctx, health=lambda: dict(HEALTHY))
        return r, calls, logs

    def test_pool_title_already_open_is_not_refiled(self):
        # one open non-PR issue whose title matches the first ENHANCEMENTS pool entry, plus two other non-PR
        # issues: the dedupe skips the pool entry, and no `issue create` is issued for it.
        first_title = W.ENHANCEMENTS[0].title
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
        first_title = W.ENHANCEMENTS[0].title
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


class IterOpenPrs(unittest.TestCase):
    """The shared per-repo PR-list fetch loop `W.iter_open_prs(repos, gh, log, tag, fields, failed)`
    (added in the next task; these tests may fail until it lands). It yields (repo, pr) pairs in repo order
    then per-repo PR order, issues the exact `gh pr list --state open` call per repo, and on a failing repo
    logs `<tag>: PR list for <repo> failed: <scrubbed stderr>`, appends the repo to `failed` (order
    preserved) and keeps going -- it never raises. Modeled on the RedMainCheck / FixHandoff FakeGh usage
    (fail_pr_list, assert_pr_list_json)."""

    R1 = "cmdemo1-workorders"
    R2 = "cmdemo1-dashboard"
    TAG = "own_prs"
    FIELDS = "number,body"

    def _pr(self, repo, number):
        return {"number": number, "repository": {"name": repo}}

    def _run(self, repos, gh, failed):
        """Consume the generator, returning (yielded_pairs, logs, failed)."""
        logs = []
        out = list(W.iter_open_prs(repos, gh, logs.append, self.TAG, self.FIELDS, failed))
        return out, logs, failed

    def test_yields_repo_pr_pairs_in_repo_then_pr_order(self):
        prs = [self._pr(self.R1, 1), self._pr(self.R1, 2), self._pr(self.R2, 7)]
        gh = FakeGh(prs=prs, assert_pr_list_json=self.FIELDS)
        failed = []
        repos = [self.R1, self.R2]
        out, logs, _ = self._run(repos, gh, failed)
        # repo order first, then per-repo PR order: R1's two PRs (in list order), then R2's one PR
        self.assertEqual(out, [(self.R1, prs[0]), (self.R1, prs[1]), (self.R2, prs[2])])
        self.assertEqual(logs, [])          # no failures: nothing logged
        self.assertEqual(failed, [])        # no failures: `failed` stays empty

    def test_the_exact_pr_list_args_reach_gh(self):
        prs = [self._pr(self.R1, 1), self._pr(self.R2, 7)]
        gh = FakeGh(prs=prs, assert_pr_list_json=self.FIELDS)
        failed = []
        repos = [self.R1, self.R2]
        self._run(repos, gh, failed)
        list_calls = [a for a in gh.calls if a[:2] == ["pr", "list"]]
        self.assertEqual(len(list_calls), len(repos))   # exactly one pr list per repo
        for args, repo in zip(list_calls, repos):
            self.assertEqual(args, ["pr", "list", "-R", f"{L.ORG}/{repo}",
                                    "--state", "open", "--limit", "100",
                                    "--json", self.FIELDS])

    def test_failed_pr_list_logs_scrubbed_and_records_failed_and_yields_nothing(self):
        gh = FakeGh(fail_pr_list=True, assert_pr_list_json=self.FIELDS)
        failed = []
        repos = [self.R1, self.R2]
        out, logs, _ = self._run(repos, gh, failed)
        self.assertEqual(out, [])          # nothing is yielded when every list fails
        # exactly one scrubbed failure line per repo, in repo order
        self.assertEqual(logs, [f"{self.TAG}: PR list for {repo} failed: {W.scrub('gh: pr list failed')}"
                                for repo in repos])
        self.assertEqual(failed, repos)    # each repo appended, order preserved

    def test_partially_failing_gh_still_yields_the_remaining_repos(self):
        prs = [self._pr(self.R1, 1), self._pr(self.R1, 2), self._pr(self.R2, 7)]
        inner = FakeGh(prs=prs, assert_pr_list_json=self.FIELDS)
        bad = self.R2   # only R2's list fails; R1's PRs must still be yielded
        def gh(args):
            if args[:2] == ["pr", "list"] and len(args) > 3 and args[3] == f"{L.ORG}/{bad}":
                return subprocess.CompletedProcess(args, 1, "gh: pr list failed", "")
            return inner(args)
        failed = []
        repos = [self.R1, self.R2]
        out, logs, _ = self._run(repos, gh, failed)
        # R1's PRs are still yielded (in order); R2 contributes nothing
        self.assertEqual(out, [(self.R1, prs[0]), (self.R1, prs[1])])
        self.assertEqual(failed, [bad])    # only the failing repo is recorded
        self.assertEqual(logs, [f"{self.TAG}: PR list for {bad} failed: {W.scrub('gh: pr list failed')}"])


class PrCheckResult(unittest.TestCase):
    """Pins the shared PrCheckResult value object (cmdemo1-system#1197): an ordered kind->labels dict plus a
    failed list, with add(kind, label), add_failed(repo) and a summary() that renders the exact result string
    each PR-list check builds -- one '<kind>: <joined labels>' part per present kind (in declared order,
    '; '-joined), 'ok' when no part is present, plus the '; list failed: <joined repos>' suffix when failed.
    The three checks' result strings (fix_handoff 'stalled:', own_green 'acted:'/'waiting:', own_pr_red
    'flagged:') are byte-identical through this object."""

    def test_empty_is_ok(self):
        self.assertEqual(W.PrCheckResult(kinds=("stalled",)).summary(), "ok")
        self.assertEqual(W.PrCheckResult().summary(), "ok")   # no kinds, no labels, no failed

    def test_single_kind_joins_labels_with_comma(self):
        r = W.PrCheckResult(kinds=("stalled",))
        r.add("stalled", "cmdemo1-dashboard#1309")
        r.add("stalled", "cmdemo1-system#652")
        self.assertEqual(r.summary(), "stalled: cmdemo1-dashboard#1309, cmdemo1-system#652")

    def test_list_failed_suffix_is_appended(self):
        r = W.PrCheckResult(kinds=("stalled",))
        self.assertEqual(r.summary(), "ok")
        r.add_failed("cmdemo1-dashboard")
        self.assertEqual(r.summary(), "ok; list failed: cmdemo1-dashboard")
        r.add("stalled", "cmdemo1-dashboard#1309")
        self.assertEqual(r.summary(), "stalled: cmdemo1-dashboard#1309; list failed: cmdemo1-dashboard")

    def test_multiple_failed_repos_join_in_order(self):
        r = W.PrCheckResult(kinds=("flagged",))
        r.add_failed("cmdemo1-workorders"); r.add_failed("cmdemo1-system")
        r.add("flagged", "cmdemo1-workorders PR #100")
        self.assertEqual(r.summary(), "flagged: cmdemo1-workorders PR #100; list failed: cmdemo1-workorders, cmdemo1-system")

    def test_multi_kind_parts_are_in_declared_order_not_insertion_order(self):
        # the own_green_prs_check case: 'acted' before 'waiting' regardless of which label is added first
        r = W.PrCheckResult(kinds=("acted", "waiting"))
        r.add("waiting", "cmdemo1-workorders PR #200")   # waiting added first
        r.add("acted", "cmdemo1-workorders PR #100 (merged)")
        self.assertEqual(r.summary(), "acted: cmdemo1-workorders PR #100 (merged); waiting: cmdemo1-workorders PR #200")
        # only waiting present (no acted): no 'acted:' part
        r2 = W.PrCheckResult(kinds=("acted", "waiting"))
        r2.add("waiting", "cmdemo1-workorders PR #200")
        self.assertEqual(r2.summary(), "waiting: cmdemo1-workorders PR #200")


class StalledBody(unittest.TestCase):
    """Pins the stalled_body(repo, issue, pr_number, fail_at, now) formatter (cmdemo1-system#1197): it returns
    the exact STALL_MARK comment body fix_handoff_check used to build inline -- the FAIL age in whole minutes
    (now - fail_at) and fail_at's '%Y-%m-%d %H:%M UTC' stamp -- byte-identical to the old inline f-string."""

    FAIL_AT = T0 + dt.timedelta(hours=1)   # 2026-01-01 01:00 UTC
    NOW = T0 + dt.timedelta(hours=1, minutes=35)   # 35 min after the FAIL

    def test_is_byte_identical_to_the_old_inline_body(self):
        fail_at, now = self.FAIL_AT, self.NOW
        mins = int((now - fail_at).total_seconds() // 60)
        expected = (f"{W.STALL_MARK}\nFix-up hand-off stalled: the review FAILed {mins} min ago "
                    f"({fail_at.strftime('%Y-%m-%d %H:%M UTC')}) and no fix commit reached PR #1311 since, with no "
                    "driver activity and no live driver. The factory bot should resume the driver or take the fix over; "
                    "nothing merges until a review passes.")
        self.assertEqual(W.stalled_body("cmdemo1-dashboard", 1309, 1311, fail_at, now), expected)

    def test_mins_is_whole_minutes_of_the_now_minus_fail_at_gap(self):
        # 35 whole minutes
        self.assertEqual(W.stalled_body("r", 1, 2, self.FAIL_AT, self.NOW).split("\n")[1],
                         "Fix-up hand-off stalled: the review FAILed 35 min ago (2026-01-01 01:00 UTC) and no fix commit reached PR #2 since, with no driver activity and no live driver. The factory bot should resume the driver or take the fix over; nothing merges until a review passes.")
        # a sub-minute gap is 0 whole minutes
        now = self.FAIL_AT + dt.timedelta(seconds=59)
        self.assertIn("the review FAILed 0 min ago", W.stalled_body("r", 1, 2, self.FAIL_AT, now))

    def test_starts_with_stall_mark_and_names_the_pr(self):
        body = W.stalled_body("cmdemo1-dashboard", 1309, 1311, self.FAIL_AT, self.NOW)
        self.assertTrue(body.startswith(W.STALL_MARK))
        self.assertIn("PR #1311", body)


class WatchdogContext(unittest.TestCase):
    """Pins the shared WatchdogContext value object: a dataclass with exactly the fields gh, clock, log,
    gapper, states and index, every field optional (default None), and a construction with all values
    round-trips them unchanged."""

    def test_is_a_dataclass_with_exactly_the_six_fields_all_optional(self):
        import dataclasses
        self.assertTrue(dataclasses.is_dataclass(W.WatchdogContext))
        fields = [f.name for f in dataclasses.fields(W.WatchdogContext)]
        self.assertEqual(fields, ["gh", "clock", "log", "gapper", "states", "index"])
        for f in dataclasses.fields(W.WatchdogContext):
            self.assertIs(f.default, None)

    def test_round_trips_the_six_fields(self):
        gh = lambda *a: None
        clock = lambda: T0
        log = print
        gapper = W._gapper
        states = []
        index = {}
        ctx = W.WatchdogContext(gh=gh, clock=clock, log=log, gapper=gapper, states=states, index=index)
        self.assertIs(ctx.gh, gh)
        self.assertIs(ctx.clock, clock)
        self.assertIs(ctx.log, log)
        self.assertIs(ctx.gapper, gapper)
        self.assertIs(ctx.states, states)
        self.assertIs(ctx.index, index)


class CheckContext(unittest.TestCase):
    """Pins the shared CheckContext value object: a dataclass with exactly the fields gh, clock, log,
    states, up and busy, every field optional (default None), and a construction with all values
    round-trips them unchanged."""

    def test_is_a_dataclass_with_exactly_the_six_fields_all_optional(self):
        import dataclasses
        self.assertTrue(dataclasses.is_dataclass(W.CheckContext))
        fields = [f.name for f in dataclasses.fields(W.CheckContext)]
        self.assertEqual(fields, ["gh", "clock", "log", "states", "up", "busy"])
        for f in dataclasses.fields(W.CheckContext):
            self.assertIs(f.default, None)

    def test_round_trips_the_six_fields(self):
        gh = lambda *a: None
        clock = lambda: T0
        log = print
        states = []
        up = []
        busy = {}
        ctx = W.CheckContext(gh=gh, clock=clock, log=log, states=states, up=up, busy=busy)
        self.assertIs(ctx.gh, gh)
        self.assertIs(ctx.clock, clock)
        self.assertIs(ctx.log, log)
        self.assertIs(ctx.states, states)
        self.assertIs(ctx.up, up)
        self.assertIs(ctx.busy, busy)


class PostCommentCtx(_GapperClean, unittest.TestCase):
    """post_comment's ctx form: the single WatchdogContext argument bundles gh, clock, log, gapper
    and states in place of the loose keyword args; item and body remain the call's own arguments.
    Modeled on the Comments tests: a FakeGh records the `issue comment` call and the posted body."""

    def test_single_ctx_posts_on_a_non_excluded_item(self):
        gh = FakeGh()
        ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=lambda s: None)
        body = "watchdog ctx comment"
        out = W.post_comment(L.Item("cmdemo1-workorders", 7), body, ctx)
        self.assertEqual(out, body)   # the returned body is the posted (scrubbed) body
        self.assertEqual(len(gh.calls), 1)
        self.assertEqual(gh.calls[0][:2], ["issue", "comment"])
        self.assertIn("7", gh.calls[0])
        self.assertIn("-R", gh.calls[0])
        self.assertIn("cmdemo1-workorders", " ".join(gh.calls[0]))
        self.assertEqual([b for _, b in gh.posted], [out])

    def test_single_ctx_posts_nothing_on_an_excluded_item(self):
        gh = FakeGh()
        ctx = W.WatchdogContext(gh=gh, clock=lambda: T0, log=lambda s: None)
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-system", 652), "hi", ctx))   # excluded: left alone
        self.assertIsNone(W.post_comment(L.Item("cmdemo1-workorders", 1672), "hi", ctx))
        self.assertEqual(gh.calls, [])   # an excluded item posts nothing: no github call at all

    def test_gap_wait_is_injected_through_the_public_comment_path_not_reaching_into_the_gapper(self):
        """The gap sleep post_comment owes is injectable through the public comment path: the sleep it
        hands to gapper.wait_for_gap is the module's own time.sleep, so replacing that sleep (without
        reaching into W._gapper) makes the owed wait land in the injected sleep and no real time.sleep runs."""
        sleeps = []
        def s(sec): sleeps.append(sec)
        W._gapper.record(("cmdemo1-workorders", 7), lambda: T0)   # the item's last comment, recorded at T0
        gh = FakeGh()
        clock = lambda: T0 + dt.timedelta(seconds=10)   # frozen just after the recorded stamp: 51 s owed
        ctx = W.WatchdogContext(gh=gh, clock=clock, log=lambda l: None)
        with mock.patch.object(W.time, "sleep", s):
            out = W.post_comment(L.Item("cmdemo1-workorders", 7), "acted", ctx)
        self.assertEqual(out, "acted")                    # the comment still posts on the public path
        self.assertEqual(sleeps, [51.0])                 # the injected sleep got the owed gap, forwarded to gapper.wait_for_gap
        self.assertEqual([c[:2] for c in gh.calls], [["issue", "comment"]])   # exactly one gh call; no real sleep ran
