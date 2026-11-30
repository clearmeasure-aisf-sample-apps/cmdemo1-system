#!/usr/bin/env python3
"""The factory's gh chokepoint (cmdemo1-system#1134): the gh policy (the Command value object, the App-token
user-only subcommands, the api/git timeout budgets), the App-token first-try, the dry-run write skip and the
rate-limit backoff, moved out of item_loop.Driver into this self-contained module so it can be unit tested in
isolation (no Driver, no network, no fake_home).

    import github as G
    G.GhRunner(log=callable, save=callable, dry=bool, api_timeout=..., git_timeout=..., runner=lambda: run, token=lambda: tok)
        .build_command(*a, write=False, timeout=None) -> (Command, resolved_timeout)   gh policy + the api budget
        .run_one(argv, use_app=False, cwd=None, timeout=None) -> CompletedProcess      App token first, bare on a refusal
        .retry_rate_limit(r, argv, is_gh=..., use_app=..., cwd=None, timeout=None)     the gh rate-limit backoff
        .wait_alive(seconds, why)                                                       sleep, re-saving gh_wait each tick
        .shown(argv)                                                                    the one-line display form

Dependencies are injected as callables, and the two that stand in for item_loop module globals -- `runner` (the
process runner, item_loop.run_cmd) and `token` (the App-token minter, item_loop.app_token) -- are zero-arg
resolvers resolved at CALL time, mirroring the Driver._sh "resolves self.sh at call time" seam: a test's
patch_run (which rebinds item_loop.run_cmd) and a direct app_token(..., runner=...) keep intercepting. Imports
only stdlib, runner (run_cmd) and scrub (scrub, add_secret_source): it never imports item_loop (item_loop imports
github -- a cycle is not acceptable).
"""
from typing import NamedTuple
import datetime as dt, os, re, shlex, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from runner import run_cmd
from scrub import scrub, add_secret_source


class Command(NamedTuple):
    """A command the driver will run, with the policy that sh() used to sniff out of argv (cmdemo1-system#947):
    `argv` is the command (a list of words or a shell string), `is_gh` says it is a `gh` call (the App-token
    first-try and the rate-limit retry apply), `app_ok` says the App token may be used for it (False for
    `pr create` / `issue create`, which stay on the user login), `write` marks a GitHub- or remote-changing step
    (skipped, logged, in dry-run). The resolved per-call timeout is NOT on the Command: build_command returns it
    alongside (a GH_API_BUDGET subcommand with no caller timeout becomes the api budget there, resolved in gh
    never in sh), and gh() hands it to sh() as the `timeout=` keyword. Built by `GhRunner.build_command`; a bare
    list or string passed to a run is a non-gh command with no App token and no rate-limit retry, and its `write`
    flag comes from the `write=` keyword."""
    argv: object
    is_gh: bool = False
    app_ok: bool = False
    write: bool = False

# Authored objects stay the bot user's: the merge gate requires PR author == BOT (cmdemo1-system#947: the
# exclusion lives here, next to build_command, not at module level -- build_command already knows what it is building).
GH_APP_USER_ONLY = {("pr", "create"), ("issue", "create")}
# gh subcommands that get the api budget when the caller passes no timeout (cmdemo1-system#968): `gh api` and
# `gh issue ...` (ensure_issue's list + create, whose exact gh kwargs are pinned). Every other gh call site
# passes its budget itself; `gh pr list` with no timeout still reaches the run with None.
GH_API_BUDGET = {"api", "issue"}
# The command timeouts this chokepoint owns, named in one place (cmdemo1-system#966): `api` is one gh api call
# (the floor matches gpu.MIN_CLIENT_TIMEOUT_S, read from the same env var so the two can never drift) and `git`
# is one git operation. The driver's other budgets (verify, evidence, gh_watch, wait_ci) stay with the driver.
TIMEOUTS = {
    "git": 600,                # one git operation
    "api": 300,                # one gh api call (floor: live via FACTORY_MIN_CLIENT_TIMEOUT_S)
}

def now(): return dt.datetime.now(dt.timezone.utc)
def iso(t=None): return (t or now()).isoformat(timespec="seconds")

# ---------------------------------------------------------------- App-token block (own API quota)
# GitHub App token for gh (own API quota). Opt-in: set GH_APP_TOKEN_CMD to a command that prints an installation token.
GH_APP_TOKEN_TTL_S = 50 * 60   # installation tokens last 1h; refresh before that
_APP_DENIED_RE = re.compile(r"HTTP 40[13]\b|Resource not accessible|Forbidden|Bad credentials|API rate limit|Repository rule violations|not authorized to push|protected branch", re.I)   # clear authorization refusals only
_APP_EXPIRED_RE = re.compile(r"HTTP 401|Bad credentials")   # the refusal that means the cached token itself is dead (re-mint it)
GH_APP_MINT_RETRY_S = 5 * 60   # a failed mint is not retried on every gh call
_app_tok = {"v": None, "at": 0.0}
# The token itself stays here (scrub.py never imports this module, so there is no cycle): it registers as a caller-owned
# secret source, so scrub() asks this cache for its value before the environment pass.
add_secret_source(lambda: _app_tok["v"])

def app_denied(output):
    """True when gh's output says the App token was refused (401/403, missing permission, branch rule, App rate limit)."""
    return bool(_APP_DENIED_RE.search("\n".join((output or "").splitlines()[-8:])))

def app_expired(output):
    """True when gh's output is an App refusal whose reason is a dead token (HTTP 401 / Bad credentials), so the
    cached installation token is dropped and re-minted on the next call. Any other App refusal keeps the cache."""
    return bool(_APP_EXPIRED_RE.search(output or ""))

def app_token(env=None, clock=time.time, runner=run_cmd):
    """Cached App installation token from $GH_APP_TOKEN_CMD, or None when unset / the command fails (callers then use the user login).
    Never logged: scrub() redacts it (ghs_ pattern and its exact value) and it is only passed to gh through GH_TOKEN.
    The mint command runs through run_cmd (#839), so on its 60 s timeout everything it started is killed with it."""
    env = os.environ if env is None else env
    cmd = env.get("GH_APP_TOKEN_CMD")
    if not cmd: return None
    age = clock() - _app_tok["at"]
    if _app_tok["v"] and age < GH_APP_TOKEN_TTL_S: return _app_tok["v"]
    if not _app_tok["v"] and _app_tok["at"] and age < GH_APP_MINT_RETRY_S: return None   # recent failed mint: negative cache
    try:
        r = runner(cmd, shell=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
        tok = (r.stdout or "").strip() if r.returncode == 0 else ""
    except Exception: tok = ""
    _app_tok.update(v=tok or None, at=clock())
    return tok or None

# ---------------------------------------------------------------- rate-limit block
# gh's own error line for a GitHub rate-limit reply, e.g. "GraphQL: API rate limit already exceeded for user ID 1.",
# "HTTP 403: API rate limit exceeded for ...", "HTTP 403: You have exceeded a secondary rate limit ...". Anchored at a
# line start and only looked for in the last lines gh printed, so a log dump that merely mentions a rate limit is not one.
RATE_LIMIT_RE = re.compile(r"(?i)^(?:graphql|http 403|http 429)\b[^:\n]*:\s.*\b(?:api rate limit (?:already )?exceeded|secondary rate limit)")
RATE_LIMIT_TAIL_LINES = 3
def is_rate_limit(text):
    """True when gh's closing error line(s) are a GitHub rate-limit reply (primary, GraphQL or secondary)."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()][-RATE_LIMIT_TAIL_LINES:]
    return any(RATE_LIMIT_RE.search(l) for l in lines)

# Waits for a rate-limited gh reply - backoff first, then a fixed wait until the limit resets.
GH_RETRY_BACKOFF = (60, 120, 240)
GH_RETRY_RESET_WAIT = 600
GH_RETRY_MAX_ATTEMPTS = 8      # retries after the first try; then the gh call fails like any other
GH_RETRY_MAX_WAIT_S = 3600     # total sleep across those retries; a retry that would pass this is not made
GH_RETRY_TICK_S = 60           # while waiting, state.json is re-saved this often so the driver still looks alive

def gh_retry_wait(attempt, waited):
    """Seconds to wait before retry number `attempt` (0-based) after `waited` seconds so far, or None to give up."""
    if attempt >= GH_RETRY_MAX_ATTEMPTS: return None
    wait = GH_RETRY_BACKOFF[attempt] if attempt < len(GH_RETRY_BACKOFF) else GH_RETRY_RESET_WAIT
    return wait if waited + wait <= GH_RETRY_MAX_WAIT_S else None


class GhRunner:
    """The gh chokepoint as one object (cmdemo1-system#1134): the gh policy (build_command), the App-token
    first-try (run_one), the rate-limit backoff (retry_rate_limit), the alive-keeping wait (wait_alive) and the
    log display form (shown), moved out of item_loop.Driver.

    Dependencies are injected; the process runner and the App-token minter are zero-arg RESOLVERS, resolved at
    call time, mirroring the Driver._sh "resolves self.sh at call time" seam: `runner()` stands in for
    item_loop.run_cmd and `token()` for item_loop.app_token, so a test's patch_run (a rebind of item_loop.run_cmd)
    and a direct app_token(..., runner=...) keep intercepting. `log(msg)` and `save(**kw)` are the driver's log /
    state callbacks; `dry` is the driver's dry-run flag; `api_timeout` / `git_timeout` are the api / git budgets
    (defaulting to the module TIMEOUTS)."""

    def __init__(self, log, save, dry, api_timeout=TIMEOUTS["api"], git_timeout=TIMEOUTS["git"], runner=None, token=None, wait=None, retry_wait=None):
        self.log = log
        self.save = save
        self.dry = dry
        self.api_timeout = api_timeout
        self.git_timeout = git_timeout
        # Resolvers, resolved at call time (the Driver._sh seam idiom): a test that rebinds item_loop.run_cmd
        # (patch_run) or drives item_loop.app_token keeps intercepting the driver's gh calls.
        self._runner = runner if runner is not None else (lambda: run_cmd)
        self._token = token if token is not None else (lambda: app_token())
        # wait: the rate-limit backoff's sleep seam. Defaults to this object's own wait_alive; the Driver wires it
        # to its own wait_alive so a test's `d.wait_alive = ...` replacement is honored at call time (same seam
        # idiom as _runner / _token). A zero-arg resolver returning the (seconds, why) -> None callable.
        self._wait = wait if wait is not None else (lambda: self.wait_alive)
        # retry_wait: the gh_retry_wait function the backoff uses, resolved at call time. Defaults to this module's
        # gh_retry_wait; the Driver wires it to item_loop's so a test's `L.GH_RETRY_MAX_ATTEMPTS = ...` rebind (which
        # item_loop.gh_retry_wait reads) is honored.
        self._retry_wait = retry_wait if retry_wait is not None else gh_retry_wait

    def build_command(self, *a, write=False, timeout=None):
        """Build a `Command` for a `gh` call and resolve its per-call timeout, returning (Command, timeout).
        `app_ok` is False for the subcommands in GH_APP_USER_ONLY (pr create / issue create stay on the user
        login); every other gh call tries the App token first. A GH_API_BUDGET subcommand with no caller timeout
        gets the api budget HERE, never in the run (resolved here, never in sh); every other subcommand keeps the
        caller timeout, and None stays None."""
        argv = ["gh", *a]
        app_ok = not (len(argv) >= 3 and tuple(argv[1:3]) in GH_APP_USER_ONLY)
        if timeout is None and len(argv) >= 2 and argv[1] in GH_API_BUDGET: timeout = self.api_timeout
        return Command(argv, is_gh=True, app_ok=app_ok, write=write), timeout

    def run_one(self, argv, use_app=False, cwd=None, timeout=None):
        """One subprocess of argv through the process runner (run_cmd owns the deadline and the process-group
        kill). A gh call goes out first on the App installation token when `use_app` (its own API quota); any
        refusal (403 / permission / branch rule) re-runs the same call on the user login, and a 401 drops the
        cached token (at=0: no negative cache) so the next call re-mints it. `argv` is a list of words or a shell
        string; shell is used only for a str. The token is minted through the token resolver, resolved at call
        time."""
        tok = self._token() if use_app else None
        if tok:
            r = self._runner()(argv, cwd=cwd, shell=isinstance(argv, str), text=True, timeout=timeout, env={**os.environ, "GH_TOKEN": tok},
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if not (r.returncode and app_denied(r.stdout)): return r
            if app_expired(r.stdout): _app_tok.update(v=None, at=0.0)   # expired: re-mint next call
            self.log("gh: App token refused; retrying this call with the user login")
        return self._runner()(argv, cwd=cwd, shell=isinstance(argv, str), text=True, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def retry_rate_limit(self, r, argv, is_gh=False, use_app=False, cwd=None, timeout=None):
        """The gh rate-limit backoff, the wait loop on its own: while the reply's closing line is a rate limit,
        wait (gh_retry_wait: backoff first, then a fixed wait until the limit resets; GH_RETRY_MAX_ATTEMPTS
        retries, GH_RETRY_MAX_WAIT_S of sleep in total) and re-run the call through run_one (App token first
        again). Returns the reply that counts: the first non-rate-limited one, or the last one when the budget
        runs out."""
        attempt = waited = 0
        while is_gh and r.returncode and is_rate_limit(r.stdout):
            wait = self._retry_wait(attempt, waited)
            if wait is None:
                self.log(f"gh rate-limited (exit {r.returncode}); giving up after {attempt} retries / {waited}s")
                return r
            self.log(f"gh rate-limited (exit {r.returncode}); retry {attempt + 1} in {wait}s")
            self._wait()(wait, f"gh rate limit, retry {attempt + 1}")
            waited += wait; attempt += 1
            r = self.run_one(argv, use_app=use_app, cwd=cwd, timeout=timeout)
        return r

    def wait_alive(self, seconds, why):
        """Sleep in GH_RETRY_TICK_S steps, re-saving state.json each step (`gh_wait`) so a driver waiting out a
        rate limit stays visibly alive. No comment here: that would itself be a rate-limited gh call."""
        left = seconds
        while left > 0:
            step = min(GH_RETRY_TICK_S, left)
            self.save(gh_wait={"why": why, "until": iso(now() + dt.timedelta(seconds=left))})
            time.sleep(step); left -= step

    def shown(self, argv):
        """The one-line display form of `argv` for logs and error text: a str stays a str, a list is shlex-quoted."""
        return argv if isinstance(argv, str) else " ".join(shlex.quote(c) for c in argv)
