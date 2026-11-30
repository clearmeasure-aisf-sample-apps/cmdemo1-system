"""Unit tests for factory/pi/github.py (GhRunner) -- the gh chokepoint moved out of item_loop.py
(cmdemo1-system#1134): the gh policy (build_command), the App-token first-try (run_one), the rate-limit
backoff (retry_rate_limit), the alive-keeping wait (wait_alive) and the log display form (shown), pinned in
isolation with no network, no Driver and no fake_home. The dry-run write skip and the check=True RuntimeError
stay with Driver.sh in item_loop.py (the write flag is resolved there before the run step) and are pinned by
the Driver-level tests in test_item_loop.py; this file covers what GhRunner itself owns. The contract it pins:

    import github as G
    G.Command(argv, is_gh=..., app_ok=..., write=...)   # the command value object (the resolved timeout is NOT on it)
    G.GhRunner(log=callable, save=callable, dry=bool, api_timeout=..., git_timeout=..., runner=lambda: run, token=lambda: tok)
        .build_command(*a, write=False, timeout=None) -> (Command, resolved_timeout)   # argv is ["gh", *a]; gh policy + api budget
        .run_one(argv, use_app=False, cwd=None, timeout=None) -> CompletedProcess      # App token first when use_app; refusal re-runs bare
        .retry_rate_limit(r, argv, is_gh=False, use_app=False, cwd=None, timeout=None) -> CompletedProcess  # gh rate-limit backoff
        .wait_alive(seconds, why)                                                        # sleep in GH_RETRY_TICK_S steps, re-saving gh_wait each step
        .shown(argv)                                                                     # the one-line display form
    G.app_token() / G._app_tok    # the cached App token (patched here, never minted for real)
    G.app_denied / G.app_expired / G.is_rate_limit / G.gh_retry_wait / G.TIMEOUTS / G.GH_RETRY_MAX_ATTEMPTS / G.GH_RETRY_MAX_WAIT_S

`runner` is a zero-arg RESOLVER (it returns the process runner, a callable (cmd, **kwargs) ->
subprocess.CompletedProcess), injected in the style of item_loop_test_fakes -- the Driver wires it to
item_loop.run_cmd so patch_run keeps intercepting; here it resolves to the fake recorder. Run:
python3 -m unittest factory/pi/test_github.py"""
import os, subprocess, sys, time, unittest
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github as G   # the moved module (it never imports item_loop)

# ---- fakes (the style of item_loop_test_fakes.py: recorders with a .calls list, swap/restore helpers) ----

class RunRecorder:
    """A fake process runner: a callable (cmd, **kwargs) -> subprocess.CompletedProcess. `.calls` is a list of
    (cmd, kwargs) for every call; `.results` the CompletedProcess each call got. Answers from `replies` -- a list
    of str / (rc, stdout) / CompletedProcess handed back in order, the last one repeating (a rate-limit loop);
    with no replies it answers rc 0, stdout ''."""
    def __init__(self, replies=None):
        self.calls, self.results = [], []
        self.replies = list(replies or [])
    def __call__(self, cmd, **k):
        self.calls.append((cmd, dict(k)))
        reply = self.replies.pop(0) if len(self.replies) > 1 else (self.replies[0] if self.replies else (0, ""))
        if isinstance(reply, subprocess.CompletedProcess):
            cp = reply
        else:
            if isinstance(reply, str): reply = (0, reply)
            rc, stdout = reply
            cp = subprocess.CompletedProcess(cmd, rc, stdout, "")
        self.results.append(cp)
        return cp

def run_recorder(replies=None):
    """One RunRecorder (the gh_recorder() factory shape of item_loop_test_fakes)."""
    return RunRecorder(replies)

class FakeLog:
    """A log(msg) replacement: a callable that appends each message to .lines."""
    def __init__(self): self.lines = []
    def __call__(self, msg): self.lines.append(msg)

def fake_log(): return FakeLog()

class FakeSave:
    """A save(**kw) replacement: a callable that appends each kwargs dict to .calls."""
    def __init__(self): self.calls = []
    def __call__(self, **kw): self.calls.append(kw)

def fake_save(): return FakeSave()

def fake_mint(token):
    """A G.app_token replacement: a zero-arg callable that returns `token` and records each mint in .calls, so a
    test can both inject the App token and assert how often (or whether) run_one asked for one."""
    calls = []
    def mint():
        calls.append(None)
        return token
    mint.calls = calls
    return mint

@contextmanager
def fake_sleep():
    """Patch time.sleep for the block to a recorder that appends each requested duration to .sleeps; yields the
    fake (a no-op clock jump, so the backoff waits and the alive-keeping ticks cost nothing)."""
    sleeps = []
    def sleep(s): sleeps.append(s)
    sleep.sleeps = sleeps
    old = time.sleep
    time.sleep = sleep
    try:
        yield sleep
    finally:
        time.sleep = old

@contextmanager
def fake_modules(swaps):
    """The item_loop_test_fakes save/swap/restore: `swaps` maps (module, "attribute") to the value it holds for
    the block; every original value is restored in a finally, in reverse order, whether the block raises or not.
    An attribute that does not already exist raises AttributeError instead of being created, so a typo fails loudly."""
    old = [(obj, name, getattr(obj, name)) for obj, name in swaps]
    try:
        for (obj, name), value in swaps.items():
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in reversed(old):
            setattr(obj, name, value)

def gh_runner(rec=None, log=None, save=None, dry=False):
    """A GhRunner on the injected fakes: rec (a RunRecorder, or a fresh one) plus log / save / dry defaults. The
    runner is the zero-arg RESOLVER that returns rec (the Driver._sh seam idiom, resolved at call time); the
    token resolver stays the default (lambda: app_token()), so patching G.app_token via fake_modules intercepts
    the mints, and the retry_wait / wait resolvers stay the defaults, so patching the G.GH_RETRY_* globals and
    time.sleep keeps working."""
    return G.GhRunner(log or fake_log(), save or fake_save(), dry, runner=lambda: rec or run_recorder())

def gh_runner_with_rec(rec=None, log=None, save=None, dry=False):
    """Like gh_runner but the same recorder is both the default and the one returned for assertions."""
    r = rec or run_recorder()
    return G.GhRunner(log or fake_log(), save or fake_save(), dry, runner=lambda: r), r

# gh's own refusal / rate-limit lines, pinned here once (the shapes item_loop_test_fakes pins for item_loop).
DENIED_403 = "gh: Resource not accessible by integration (HTTP 403)"    # App refusal, token still alive
RATE_LIMITED = "HTTP 403: API rate limit exceeded for user ID 1."       # a real gh rate-limit line

class BuildCommand(unittest.TestCase):   # (1) build_command / the gh policy
    def test_plain_gh_read(self):
        c, t = gh_runner().build_command("pr", "list", "-R", "org/repo")
        self.assertEqual(c.argv, ["gh", "pr", "list", "-R", "org/repo"])   # argv is ["gh", *a]
        self.assertTrue(c.is_gh)
        self.assertTrue(c.app_ok)
        self.assertFalse(c.write)
        self.assertIsNone(t)   # `pr` is not in GH_API_BUDGET: no caller timeout, none invented

    def test_app_user_only_subcommands_are_not_app_ok(self):
        for sub in (("pr", "create"), ("issue", "create")):   # GH_APP_USER_ONLY: stay on the user login
            c, t = gh_runner().build_command(*sub, "--title", "t")
            self.assertFalse(c.app_ok, sub)
            self.assertTrue(c.is_gh, sub)
        c, t = gh_runner().build_command("pr", "view", "1")
        self.assertTrue(c.app_ok)   # the same first word, a different verb

    def test_write_flag(self):
        c, t = gh_runner().build_command("issue", "comment", "1", write=True)
        self.assertTrue(c.write)
        c, t = gh_runner().build_command("issue", "comment", "1")
        self.assertFalse(c.write)

    def test_gh_api_budget_subcommand_gets_the_api_timeout(self):
        for sub in ("api", "issue"):   # GH_API_BUDGET: no caller timeout -> TIMEOUTS["api"]
            c, t = gh_runner().build_command(sub, "list")
            self.assertEqual(t, G.TIMEOUTS["api"], sub)

    def test_other_subcommands_keep_the_caller_timeout(self):
        c, t = gh_runner().build_command("pr", "list", timeout=1234)
        self.assertEqual(t, 1234)
        c, t = gh_runner().build_command("api", "repos/o/r", timeout=77)
        self.assertEqual(t, 77)   # a budget subcommand keeps its own caller timeout

    def test_run_one_invents_no_timeout_for_a_bare_list(self):
        """The run path (a bare list / shell string, not a Command) passes its timeout through: None stays None,
        gh budgets never leak in."""
        r, rec = gh_runner_with_rec(run_recorder(["ok"]))
        r.run_one(["git", "status"])
        self.assertEqual(len(rec.calls), 1)
        self.assertIsNone(rec.calls[0][1].get("timeout"))

class RunOne(unittest.TestCase):   # (2) run_one: the App token first, bare on a refusal, drop the cache on a dead token
    def test_app_ok_call_goes_out_once_with_the_token_env(self):
        r, rec = gh_runner_with_rec(run_recorder(["42"]))
        mint = fake_mint("test-app-token-123456")
        with fake_modules({(G, "app_token"): mint}):
            cp = r.run_one(["gh", "pr", "list"], use_app=True)
        self.assertEqual(cp.returncode, 0)
        self.assertEqual(len(rec.calls), 1)                       # answered on the App token, no re-run
        self.assertEqual(len(mint.calls), 1)                      # the token was minted exactly once
        cmd, kw = rec.calls[0]
        self.assertEqual(cmd, ["gh", "pr", "list"])
        env = kw.get("env") or {}
        self.assertEqual(env.get("GH_TOKEN"), "test-app-token-123456")   # the App token exported as GH_TOKEN
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))        # the rest of the environment is inherited

    def test_app_denied_reruns_the_same_argv_without_a_token(self):
        r, rec = gh_runner_with_rec(run_recorder([(1, DENIED_403), (0, "42")]))
        with fake_modules({(G, "app_token"): fake_mint("test-app-token-123456")}):
            cp = r.run_one(["gh", "pr", "view", "1"], use_app=True)
        self.assertEqual(cp.returncode, 0)                        # the bare re-run answers
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.calls[0][0], rec.calls[1][0])         # the same argv, re-run
        self.assertEqual(rec.calls[0][1].get("env", {}).get("GH_TOKEN"), "test-app-token-123456")
        self.assertNotIn("test-app-token-123456", (rec.calls[1][1].get("env") or {}).values())   # no token on the retry

    def test_dead_token_reply_drops_the_cached_token(self):
        for out in ("HTTP 401", "Bad credentials"):   # app_expired: the cached token itself is dead (re-mint it)
            tok = {"v": "stale-token", "at": 12345.0}
            r, rec = gh_runner_with_rec(run_recorder([(1, out)]))
            with fake_modules({(G, "app_token"): fake_mint("test-app-token-123456"), (G, "_app_tok"): tok}):
                r.run_one(["gh", "api", "repos/o/r"], use_app=True)
            self.assertIsNone(tok["v"])
            self.assertEqual(tok["at"], 0)   # dropped: no negative cache, the next call re-mints

    def test_app_denied_but_alive_token_keeps_the_cache(self):
        tok = {"v": "stale-token", "at": 12345.0}
        r, rec = gh_runner_with_rec(run_recorder([(1, DENIED_403), (0, "42")]))
        with fake_modules({(G, "app_token"): fake_mint("test-app-token-123456"), (G, "_app_tok"): tok}):
            r.run_one(["gh", "api", "repos/o/r"], use_app=True)
        self.assertEqual(tok, {"v": "stale-token", "at": 12345.0})   # a 403 is a refusal, not an expiry

    def test_user_only_and_non_gh_never_get_a_token(self):
        for argv in (["gh", "pr", "create", "--title", "t"],    # app_ok=False: pr create / issue create stay on the user login
                     ["gh", "pr", "list"],                      # use_app=False: no mint, no env token
                     ["git", "status"]):                        # and neither is a non-gh command
            r, rec = gh_runner_with_rec(run_recorder(["ok"]))
            mint = fake_mint("test-app-token-123456")
            with fake_modules({(G, "app_token"): mint}):
                r.run_one(argv)   # use_app defaults to False
            self.assertEqual(len(rec.calls), 1)
            self.assertEqual(len(mint.calls), 0)         # never even asked for a token
            self.assertNotIn("test-app-token-123456", (rec.calls[0][1].get("env") or {}).values())

    def test_shell_only_for_a_str(self):
        r, rec = gh_runner_with_rec(run_recorder(["ok"]))
        r.run_one(["git", "status"])
        r.run_one("git status")
        self.assertIs(rec.calls[0][1].get("shell"), False)   # a list of words: no shell
        self.assertIs(rec.calls[1][1].get("shell"), True)    # a shell string: shell only here

class RetryRateLimit(unittest.TestCase):   # (3) retry_rate_limit: the gh rate-limit backoff
    def test_backoff_sequence_and_the_give_up_bounds(self):
        self.assertEqual([G.gh_retry_wait(a, 0) for a in range(4)], [60, 120, 240, 600])   # backoff first, then 600
        self.assertIsNone(G.gh_retry_wait(G.GH_RETRY_MAX_ATTEMPTS, 0))                      # no retry past the attempt cap
        self.assertIsNone(G.gh_retry_wait(0, 10 ** 9))                                      # no retry past the total-wait cap

    def test_is_rate_limit_pins_real_gh_lines_only(self):
        self.assertTrue(G.is_rate_limit(RATE_LIMITED))
        self.assertTrue(G.is_rate_limit("GraphQL: API rate limit already exceeded for user ID 1."))
        self.assertFalse(G.is_rate_limit("HTTP 404: Not Found"))
        self.assertFalse(G.is_rate_limit("test asserts 'secondary rate limit' handling"))    # a mention is not a reply

    def test_rate_limited_replies_retry_with_backoff_then_give_up_returning_the_last(self):
        rec = run_recorder([(1, RATE_LIMITED)])   # every try is rate-limited
        log, save = fake_log(), fake_save()
        r = G.GhRunner(log, save, False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "api", "repos/o/r"], 1, RATE_LIMITED, "")
        with fake_sleep() as sleep:
            cp = r.retry_rate_limit(first, ["gh", "api", "repos/o/r"], is_gh=True)
        self.assertEqual(cp.returncode, 1)
        self.assertIs(cp, rec.results[-1])                        # the last reply is the one that counts
        self.assertEqual(len(rec.calls), G.GH_RETRY_MAX_ATTEMPTS)  # then the gh call fails like any other
        waits, a, w = [], 0, 0
        while (x := G.gh_retry_wait(a, w)) is not None: waits.append(x); a += 1; w += x
        self.assertEqual(waits, [60, 120, 240, 600, 600, 600, 600, 600])   # the backoff the waits had to follow
        self.assertEqual(sum(sleep.sleeps), sum(waits))            # the sleeps are exactly those waits
        self.assertTrue(any("giving up" in line for line in log.lines))
        self.assertTrue(save.calls)                                # state kept alive while waiting out the limit

    def test_a_later_try_succeeds(self):
        rec = run_recorder([(1, RATE_LIMITED), (0, "42")])
        r = G.GhRunner(fake_log(), fake_save(), False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "api", "repos/o/r"], 1, RATE_LIMITED, "")
        with fake_sleep() as sleep:
            cp = r.retry_rate_limit(first, ["gh", "api", "repos/o/r"], is_gh=True)
        self.assertEqual(cp.returncode, 0)
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(sum(sleep.sleeps), 60 + 120)              # the backoff before each retry

    def test_capped_by_max_attempts(self):
        rec = run_recorder([(1, RATE_LIMITED)])
        r = G.GhRunner(fake_log(), fake_save(), False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "api", "x"], 1, RATE_LIMITED, "")
        with fake_modules({(G, "GH_RETRY_MAX_ATTEMPTS"): 4, (G, "GH_RETRY_MAX_WAIT_S"): 10 ** 6}), fake_sleep() as sleep:
            cp = r.retry_rate_limit(first, ["gh", "api", "x"], is_gh=True)
        self.assertEqual(cp.returncode, 1)
        self.assertEqual(len(rec.calls), 4)
        self.assertEqual(sum(sleep.sleeps), 60 + 120 + 240 + 600)

    def test_capped_by_max_total_wait(self):
        rec = run_recorder([(1, RATE_LIMITED)])
        r = G.GhRunner(fake_log(), fake_save(), False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "api", "x"], 1, RATE_LIMITED, "")
        with fake_modules({(G, "GH_RETRY_MAX_ATTEMPTS"): 100, (G, "GH_RETRY_MAX_WAIT_S"): 1000}), fake_sleep() as sleep:
            cp = r.retry_rate_limit(first, ["gh", "api", "x"], is_gh=True)
        self.assertEqual(cp.returncode, 1)
        self.assertEqual(len(rec.calls), 3)                        # a 4th wait (600) would pass 1000s in total
        self.assertEqual(sum(sleep.sleeps), 60 + 120 + 240)

    def test_non_rate_limit_failure_is_never_retried(self):
        rec = run_recorder([(1, "HTTP 404: Not Found")])
        r = G.GhRunner(fake_log(), fake_save(), False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "api", "x"], 1, "HTTP 404: Not Found", "")
        cp = r.retry_rate_limit(first, ["gh", "api", "x"], is_gh=True)
        self.assertIs(cp, first)
        self.assertEqual(rec.calls, [])

    def test_a_non_gh_call_is_never_retried(self):
        """is_gh=False (the policy for a bare list / shell string, decided by the caller, never sniffed out of
        argv): even a rate-limited reply is not retried."""
        rec = run_recorder([(1, RATE_LIMITED)])
        r = G.GhRunner(fake_log(), fake_save(), False, runner=lambda: rec)
        first = subprocess.CompletedProcess(["gh", "pr", "list"], 1, RATE_LIMITED, "")
        cp = r.retry_rate_limit(first, ["gh", "pr", "list"], is_gh=False)
        self.assertIs(cp, first)
        self.assertEqual(rec.calls, [])

class WaitAlive(unittest.TestCase):   # (4) wait_alive: the alive-keeping sleep of the rate-limit backoff
    def test_ticks_in_retry_tick_steps_and_saves_gh_wait_each_tick(self):
        save = fake_save()
        r = G.GhRunner(fake_log(), save, False, runner=lambda: run_recorder())
        with fake_sleep() as sleep:
            r.wait_alive(150, "gh rate limit, retry 2")
        self.assertEqual(sleep.sleeps, [G.GH_RETRY_TICK_S, G.GH_RETRY_TICK_S, 30])   # the last step is the remainder
        self.assertEqual(len(save.calls), 3)
        for kw in save.calls:
            self.assertIn("gh_wait", kw)
            self.assertEqual(kw["gh_wait"]["why"], "gh rate limit, retry 2")
            self.assertIn("until", kw["gh_wait"])

class Shown(unittest.TestCase):   # (5) shown: the one-line display form
    def test_str_stays_a_str(self):
        self.assertEqual(gh_runner().shown("git status"), "git status")

    def test_list_is_shlex_quoted(self):
        self.assertEqual(gh_runner().shown(["gh", "pr", "create", "--title", "t", "--body", "a b"]),
                         "gh pr create --title t --body 'a b'")
