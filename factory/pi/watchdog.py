#!/usr/bin/env python3
"""Shared factory watchdog: a small registry of checks that run from the CLI
(`python3 factory/pi/watchdog.py run`) and that the Pi driver's exit hook (item_loop.watchdog_exit) runs
once when a driver run ends. No schedule: the repo's rules wake the bot on GitHub events only.

    python3 factory/pi/watchdog.py run

Scope: cmdemo1-workorders, cmdemo1-dashboard and cmdemo1-system.

Shared hard-rule guards used by every check: excluded items are left alone (item_loop's NEVER_MERGE and
HANDS_OFF, plus system #652 and workorders #1672); the WIP cap is item_loop's wip_limit; items whose driver
is alive and progressing are skipped; a check comments only when it took an action, and comments on one
item are at least COMMENT_GAP_S apart; every log line and comment is scrubbed of secrets and tunnel URLs.
A check's failure is caught and logged; it never changes the caller's result.

Check 2 (fix_handoff_check): a driver PR whose latest review FAIL is 20+ min old with no fix commit and no driver
activity gets one flagged comment on its issue and on the PR (read-only otherwise).

Check 3 (own_green_prs_check, run via run_checks(own_prs=True) / the `run-own-prs` CLI / the driver-exit hook's
full set): an own (cm-ai-ops-bot) PR that is green, mergeable and unmerged gets the independent Pi review on a
healthy GPU other than the author's, and is squash-merged with --match-head-commit (item_loop.merge_args: never
--delete-branch) only on PASS. A `Not merging until Jeffrey confirms` comment holds a PR unconditionally; an
unaddressed `Review: FAIL` or `Blocker:` (no commit and no Review: PASS after it) holds it too; an item with a
live driver is left to the driver.

own_pr_red_check (run via run_checks(own_prs=True) / the `run-own-prs` CLI / the driver-exit hook's full set,
not registered): an own (cm-ai-ops-bot) PR whose required checks are red gets one flag comment per head SHA
(a RED_MARK comment keyed on the PR's full headRefOid). Guards: the PR must be by the bot; excluded items
(NEVER_MERGE, HANDS_OFF, #652, #1672) are left alone; a live driver for the closing issue is left alone;
a WIP-full repo is left alone; the required checks must be RED (item_loop.MergeGate.required_state).
It never launches or resumes a driver, never writes state.json, and never edits run dirs.

Check 4 (red_main_check): for each repo, the default-branch head sha's push runs (newest run per workflow) decide
red (some run failed), green (every run completed success/skipped/neutral) or unknown (no runs, in progress,
cancelled, timed out, action required, a failed lookup: nothing changes). Red sets the `<repo> main` intake flag in
item_loop's red.json and files one `Fix forward: <repo> main is red` issue (label fix-forward, assigned to the bot)
unless one is open or the open-issue lookup failed; green clears that flag. Deploy keys (`<dep> <env>`) are never
touched, no comment is posted, and the check never raises.

Check 6 (bot_enhancements_check): the bot keeps at least ENH_FLOOR (3) open enhancement issues (labels
enhancement + cursor-pi-lane, assigned to the bot) across the scope repos. One REST lookup per repo (non-PR issues
only) counts the open ones whose driver is not alive and progressing -- an in-flight enhancement is not in the Todo
queue and is left to its driver -- and the same lookup's titles feed the title dedupe. Below the floor the check
files up to min(ENH_MAX_PER_RUN, ENH_FLOOR - count) entries of the curated ENHANCEMENTS pool in order (each body
already carries a substantive `## Refactoring research` section), skipping entries whose title is already open, and
puts each filed issue on organization project 679 in Todo. It never posts comments, never writes state.json, never
touches the EXCLUDED items, and never raises.

Check 1: GPU health for pro5000, pro6000 (RTX PRO 6000), obs (RTX 5070 Ti) and ts3 (RTX 5060 Ti) via the gpu.py models list
(read-only: one GET /models per GPU; it never starts, stops or warms a model server). A down GPU is
reported in the log and in run_checks' result, and GPU selection routes to the healthy GPUs.

item_loop imports watchdog only lazily (inside watchdog_exit), so importing item_loop here cannot be circular.
"""
import argparse, collections, contextlib, datetime as dt, json, os, re, subprocess, sys, tempfile, time
import dataclasses
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import gpu as G
import item_loop as L
from scrub import scrub   # the shared rule set directly (leaf import, #931): watchdog -> scrub, never through the driver module

REPOS = ("cmdemo1-workorders", "cmdemo1-dashboard", "cmdemo1-system")

# ---------------------------------------------------------------- shared hard-rule guards (used by every check)
# item_loop's NEVER_MERGE and HANDS_OFF, plus the excluded issues Jeffrey named: system #652, workorders #1672.
EXCLUDED = L.NEVER_MERGE | L.HANDS_OFF | {L.Item("cmdemo1-system", 652), L.Item("cmdemo1-workorders", 1672)}
COMMENT_GAP_S = 61.0   # never two comments on one item within a minute

class CommentGapper:
    """The watchdog's per-item last-comment state and the COMMENT_GAP_S policy: at most one comment per item
    within a minute. Owns the (repo, int(issue)) -> iso time map (state.json is never written)."""
    def __init__(self):
        self._last = {}

    def last(self, key):
        """The iso time of the watchdog's last comment on `key` ((repo, int(issue))), or None."""
        return self._last.get(key)

    def record(self, key, clock):
        """Remember that the watchdog commented on `key` now (clock() gives the current time)."""
        self._last[key] = clock().isoformat()

    def clear(self):
        """Drop every recorded last comment (tests reset between runs)."""
        self._last = {}

    def wait_for_gap(self, key, last_driver_stamp, clock, sleep=None):
        """Sleep so a comment lands at least COMMENT_GAP_S after the newer of the gapper's own last stamp for
        `key` and `last_driver_stamp` (the item state's last_comment_at): wait = COMMENT_GAP_S -
        (clock() - last).total_seconds(); sleeps via the injected `sleep` (defaults to time.sleep) only when
        wait > 0; with no stamps there is nothing to wait for."""
        sleep = sleep or time.sleep
        stamps = [t for t in (self._last.get(key), last_driver_stamp) if t]
        if not stamps:
            return
        last = max(dt.datetime.fromisoformat(t) for t in stamps)
        wait = COMMENT_GAP_S - (clock() - last).total_seconds()
        if wait > 0:
            sleep(wait)

_gapper = CommentGapper()   # the shared watchdog instance: the issue-then-PR double posts stay spaced

def excluded(*args):
    """Hard rule: a check must never touch these items (no action, no comment).
    Accepts either a single Item (L.Item(repo, issue)) or (repo, issue) with issue as int or str."""
    if len(args) == 1:
        item = args[0]
        repo, issue = item
    else:
        repo, issue = args
    issue = int(issue)
    return L.Item(repo, issue) in EXCLUDED or bool(L.held(repo, issue))   # + a run dir HOLD file (t85u)

def wip_limit(repo):
    """Hard rule: the per-repo WIP cap, reused from item_loop (3 per repo, dashboard 8)."""
    return L.wip_limit(repo)

def latest_activity(state):
    """The driver-activity stamp on an item state as a datetime: `progress_at` when present (a non-empty
    stamp is preferred regardless of recency), else `start`, matching the old inline `progress_at or start`
    fallback. The stamp is parsed from its ISO string (a 'Z' suffix is normalized to '+00:00'); a naive stamp
    yields a naive datetime, a tz-bearing stamp a tz-aware one. Returns None when no stamp is present."""
    st = state or {}
    p = st.get('progress_at') or st.get('start')
    if not p:
        return None
    return dt.datetime.fromisoformat(p.replace('Z', '+00:00'))

def alive_progressing(state, at=None):
    """Skip guard: True while the item's driver is alive and still progressing (a live pid with progress no
    older than item_loop's HEARTBEAT_MIN). A check leaves such items to their driver."""
    st = state or {}
    if not L.pid_alive(st.get("pid")):
        return False
    at = at or L.now()
    last = latest_activity(st)
    if last is None:
        return True
    return (at - last).total_seconds() < L.HEARTBEAT_MIN * 60

def wip_full(states, repo, me=None, alive=L.pid_alive):
    """True while the repo is at its WIP cap (item_loop's repo_wip): a check must not open new work there."""
    return L.repo_wip(states, repo, me, alive) >= wip_limit(repo)

def state_index(states):
    """The one-pass (repo, int(issue)) -> state index over the raw [(run, state)] list: the single build every
    O(1) item lookup in the watchdog shares (#1092), so the (repo, int(issue)) key is canonicalized in one place
    (str issue numbers normalize to int here). Returns a plain dict keyed by (repo, int(issue)) -- an L.Item is
    equal to and hashes like that tuple, so .get accepts either. Build it once per check run
    (fix_handoff_check, own_green_prs_check, own_pr_red_check, bot_enhancement_count) and pass the index in.
    First entry wins on a duplicate (repo, issue), matching the old next(...) linear scan."""
    m = {}
    for _, s in states or []:
        repo, issue = s.get("repo"), s.get("issue")
        if repo is None or issue is None:
            continue
        key = (repo, int(issue))
        if key not in m:
            m[key] = s   # first state wins, matching next() semantics
    return m

def state_for(states, item, index=None):
    """The item's driver state ({} when the item has no recorded run): the one (repo, issue) lookup every check
    uses for the driver-alive guard and the author-GPU rule. `states` is the raw [(run, state)] list; pass a
    prebuilt `index` (the dict from state_index) for an O(1) lookup, otherwise one is built from `states`."""
    repo, issue = item
    if index is not None:
        return index.get((repo, int(issue)), {})
    return state_index(states).get((repo, int(issue)), {})

def gh_subprocess(args):
    return subprocess.run(["gh", *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

@contextlib.contextmanager
def gh_body_file(body, prefix):
    """Write `body` to a temp file and yield its path; the file is unlinked when the block ends."""
    with tempfile.NamedTemporaryFile("w", prefix=prefix, suffix=".md", delete=False) as f:
        f.write(body)
        p = f.name
    try:
        yield p
    finally:
        os.unlink(p)

def gh_json(gh, args, what):
    """One gh call whose stdout is JSON: raises RuntimeError (with gh's output, or `what failed`) on a non-zero
    exit and json.loads the stdout (empty output reads as [])."""
    r = gh(args)
    if r.returncode != 0: raise RuntimeError(r.stdout or what + " failed")
    return json.loads(r.stdout or "[]")

def gh_out(gh, args, what):
    """One gh call whose stdout is plain text: raises RuntimeError (with gh's output, or `what` -- the complete
    fallback message, unlike gh_json's `what` + " failed") on a non-zero exit and returns the stdout ("" when the
    CLI printed nothing)."""
    r = gh(args)
    if r.returncode != 0: raise RuntimeError(r.stdout or what)
    return r.stdout or ""

def iter_open_prs(repos, gh, log, tag, fields, failed):
    """The shared per-repo open-PR list loop (cmdemo1-system#1197): for each repo in `repos` (in order) it
    issues the check's exact `gh pr list --state open` call (one call per repo, `--json fields`), and yields
    (repo, pr) for every open PR -- repo order first, then per-repo PR order. It is the one list loop
    fix_handoff_check, own_green_prs_check and own_pr_red_check share: a repo whose list fails is logged as
    `<tag>: PR list for <repo> failed: <scrubbed error>`, appended to `failed` (order preserved) and skipped,
    and the loop keeps going with the next repo -- it never raises.
    `failed` is the caller's list (the checks' `failed` accumulators), mutated in place."""
    for repo in repos:
        try:
            prs = gh_json(gh, ["pr", "list", "-R", f"{L.ORG}/{repo}", "--state", "open", "--limit", "100",
                               "--json", fields], "gh pr list")
        except Exception as e:
            log("%s: PR list for %s failed: %s" % (tag, repo, scrub(str(e)))); failed.append(repo); continue
        for pr in prs:
            yield (repo, pr)

@dataclass
class WatchdogContext:
    """The shared watchdog context value object: bundles gh, clock, log, gapper and states so a check can
    pass them as one object instead of loose keyword args. Every field is optional (default None)."""
    gh: object = None
    clock: object = None
    log: object = None
    gapper: object = None
    states: object = None
    index: dict = None

@dataclass
class CheckContext:
    """The per-check-run value object for checks 2/3/red: bundles the derived defaults (gh or gh_subprocess,
    clock or L.now, log or print, states or L.all_states()) plus check 3's health-derived up/busy, so a check
    builds it once and threads it through its per-PR helpers instead of loose args. Every field defaults to None
    (the builder _check_ctx applies the defaults)."""
    gh: object = None
    clock: object = None
    log: object = None
    states: object = None
    up: object = None
    busy: object = None

def _check_ctx(ctx, up=None, busy=None):
    """One CheckContext per check run: unpacks an optional WatchdogContext (or None), applies the four
    or-defaults (gh or gh_subprocess, clock or L.now, log or print, states or L.all_states()), and returns
    CheckContext(gh, clock, log, states, up, busy)."""
    gh = clock = log = states = None
    if ctx is not None:
        gh, clock, log, states = ctx.gh, ctx.clock, ctx.log, ctx.states
    return CheckContext(gh=gh or gh_subprocess, clock=clock or L.now, log=log or print,
                        states=states if states is not None else L.all_states(), up=up, busy=busy)

class PrCheckResult:
    """The shared result-string assembly for the three per-repo PR-list checks (cmdemo1-system#1197): an ordered
    kind->labels dict plus the failed-repo list, with add(kind, label), add_failed(repo) and a summary() that
    renders the exact string each check builds -- one '<kind>: <joined labels>' part per present kind (kinds in
    their declared order, '; '-joined), 'ok' when no part is present, plus the '; list failed: <joined repos>'
    suffix when a repo's list failed. The checks declare their kinds in order ('stalled' / ('acted','waiting') /
    'flagged') so the part order is fixed regardless of PR order. `failed` is the list iter_open_prs appends to."""
    def __init__(self, kinds=()):
        self._kinds = {k: [] for k in kinds}   # ordered by the declared kind order
        self.failed = []
    def add(self, kind, label):
        self._kinds.setdefault(kind, []).append(label)
    def add_failed(self, repo):
        self.failed.append(repo)
    def summary(self):
        parts = ["%s: %s" % (k, ", ".join(v)) for k, v in self._kinds.items() if v]
        out = "ok" if not parts else "; ".join(parts)
        return out + ("; list failed: " + ", ".join(self.failed) if self.failed else "")

def post_comment(item, body, states, ctx=None, sleep=None):
    """Comment only when a check took an action: the body must be non-empty, the item must not be excluded
    and its driver must not be alive and progressing; a comment lands at least COMMENT_GAP_S after the
    watchdog's own last comment on that item (its own tracking, kept in this module) and after the item's
    last driver comment (read from the caller's state, never written there); the posted body is scrubbed.
    `states` is the raw [(run, state)] list (the caller's source of truth); the O(1) driver-state lookup uses
    the context's prebuilt `index` (ctx.index, state_index(states)) -- the index is built from the same
    `states`, so they cannot drift apart. Alternatively pass a WatchdogContext in the states position: it
    unpacks gh, clock, log, gapper, states and index from the context. `sleep` is an injectable sleep callable
    (like clock/log/gapper) forwarded to `gapper.wait_for_gap`; when None it defaults to `time.sleep`. Returns
    the posted body, or None when nothing was posted."""
    gh = clock = log = gapper = None
    index = None
    if isinstance(states, WatchdogContext):
        ctx = states
        gh, clock, log, gapper, states = ctx.gh, ctx.clock, ctx.log, ctx.gapper, ctx.states
        index = ctx.index
    elif ctx is not None:
        gh, clock, log, gapper = ctx.gh, ctx.clock, ctx.log, ctx.gapper
        index = ctx.index
    gapper = gapper or _gapper
    clock = clock or L.now
    log = log or print
    body = scrub(body)
    if not body or excluded(item):
        return None
    st = state_for(states, item, index)
    if alive_progressing(st, clock()):
        return None
    repo, issue = item
    key = L.Item(repo, int(issue))
    gapper.wait_for_gap(key, st.get("last_comment_at"), clock, sleep=sleep or time.sleep)
    with gh_body_file(body, "wd-comment-") as p:
        r = (gh or gh_subprocess)(["issue", "comment", str(issue), "-R", f"{L.ORG}/{repo}", "--body-file", p])
    if r.returncode != 0:
        log("watchdog comment on %s#%s failed: %s" % (repo, issue, scrub(r.stdout or "")))
        return None
    gapper.record(key, clock)
    return body

# ---------------------------------------------------------------- check registry
CHECKS = []

def register(check):
    """Register one check: (repos, gh, health, clock, log) -> result."""
    CHECKS.append(check)
    return check

def run_checks(repos=REPOS, gh=None, health=None, clock=None, log=None, own_prs=False):
    """Run every registered check exactly once. Each check gets (repos, ctx, health); a check's
    failure is caught, scrubbed and logged, and appears in the result list as 'error: <message>'.
    With own_prs=True, check 3 (own_green_prs_check) runs after the registered checks -- the full set the
    driver-exit hook uses (the `run-own-prs` CLI entry). Returns [(check name,
    result), ...]; the caller's result is never changed."""
    log = log or print
    gh = gh or gh_subprocess
    health = health or L.gpu_health   # the driver's shared GpuHealthCache probe (cmdemo1-system#868), so an exit hook never fires three fresh GETs
    clock = clock or L.now
    states = L.all_states()
    ctx = WatchdogContext(gh=gh, clock=clock, log=log, states=states, index=state_index(states))
    results = []
    checks = list(CHECKS) + ([own_green_prs_check, own_pr_red_check] if own_prs else [])
    for c in checks:
        try:
            results.append((c.__name__, c(repos=repos, ctx=ctx, health=health)))
        except Exception as e:
            msg = scrub(str(e))
            log("watchdog check %s failed: %s" % (c.__name__, msg))
            results.append((c.__name__, "error: " + msg))
    return results

@register
def gpu_health_check(repos=REPOS, ctx=None, health=None):
    """Check 1: GPU health for pro5000, pro6000 (RTX PRO 6000), obs (RTX 5070 Ti) and ts3 (RTX 5060 Ti) via the gpu.py models list
    (read-only: one GET /models per GPU; it never starts, stops or warms a model server). A down GPU is
    reported in the log and in this check's result ("down: <gpu>"), and GPU selection routes to the healthy
    GPUs; selection never picks a down GPU. All GPUs healthy is a no-op ("ok", no comment)."""
    gh, clock, log = (ctx.gh, ctx.clock, ctx.log) if ctx is not None else (None, None, None)
    log = log or print
    h = health()
    up = G.available(h)
    down = [g for g in G.GPUS if g not in up]
    for g in down:
        s, d = h[g]
        log("watchdog GPU %s (%s): %s - %s" % (g, G.GPUS[g]["label"], s, scrub(d)))
    if not up:
        log("watchdog: no GPU is healthy; ask Jeffrey (never restart or warm a server)")
        return "no healthy GPU"
    busy = L.busy_gpus(L.all_states(), alive=L.pid_alive)
    picks = {size: G.pick_gpu(size, up, busy) for size in ("large", "small")}
    for size, g in picks.items():
        if g is not None and g not in up:
            raise RuntimeError("GPU selection routed a %s item to the down GPU %s" % (size, g))
    log("watchdog GPU selection: " + ", ".join(
        "%s -> %s" % (size, picks[size] or "wait for a free healthy GPU") for size in ("large", "small")))
    return "ok" if not down else "down: " + ", ".join(down)

# ---------------------------------------------------------------- check 2: stalled fix-up hand-offs
FIX_HANDOFF_MIN = 20                                   # a review FAIL with no fix commit and no driver activity for this long
REVIEW_FAIL_HEAD = "Review → In Progress\n\nReview: FAIL"   # the driver's review-FAIL journal comment (st_review)
STALL_MARK = "<!-- watchdog-fix-handoff-stalled -->"   # one flag per FAIL: a later FAIL can be flagged again
QUIET_HEADS = ("Status: no progress",)                 # driver heartbeats are not activity

def _ts(s):
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))

def _sorted_comments(comments):
    return sorted([Comment(c.get('body') or '', _ts(c['created_at'])) for c in comments or [] if c.get('created_at')], key=lambda c: c.at)

def fix_handoff_stalled(comments, head_at, at, minutes=FIX_HANDOFF_MIN):
    """Pure rule for check 2. `comments` is the issue journal ([{"body", "created_at"}], any order), `head_at` the
    newest commit time on the PR (or None). Returns the time of the latest review FAIL when its fix-up hand-off has
    stalled: the FAIL is at least `minutes` old, no commit reached the PR after it, no comment after it other than
    driver heartbeats shows activity, and the watchdog has not flagged it yet. Otherwise None."""
    cs = _sorted_comments(comments)
    fails = [c for c in cs if c.is_review_fail()]
    if not fails: return None
    fail_at = fails[-1].at
    if (at - fail_at).total_seconds() < minutes * 60: return None
    if head_at is not None and _ts(head_at) > fail_at: return None
    for c in cs:
        if c.at <= fail_at: continue
        if STALL_MARK in c.body: return None           # already flagged
        if not c.is_heartbeat(): return None   # the driver (or someone) acted after the FAIL
    return fail_at

def _json_lines(text):
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line: out.append(json.loads(line))
    return out

PR_LIST_FIELDS = "number,body,closingIssuesReferences,headRefOid"

def issue_comments(repo, n, gh):
    """One item's journal, newest included: the `gh api --paginate` issue/PR comment list as [{body, created_at}]"""
    out = gh_out(gh, ["api", "--paginate", f"repos/{L.ORG}/{repo}/issues/{n}/comments?per_page=100",
                      "--jq", ".[] | {body, created_at}"], "gh api comments failed")
    return _json_lines(out)

def head_commit_at(repo, pr, gh):
    """Committer time of the PR's head commit (one REST call, only for a PR that already has a stale FAIL)."""
    out = gh_out(gh, ["api", f"repos/{L.ORG}/{repo}/commits/{pr['headRefOid']}", "--jq", ".commit.committer.date"], "head commit lookup failed")
    if not (out or "").strip(): raise RuntimeError(out or "head commit lookup failed")
    return out.strip()

def driver_alive(states, item, alive=None, index=None):
    """True when any driver run for the item has a live pid: a running driver (mid-fix, waiting on CI or a review
    GPU) is never reported as a hand-off that did not run, however stale its progress stamp is. Routes through the
    same (repo, int(issue)) index the rest of the watchdog shares: pass the check's prebuilt `index` (a
    (repo, int(issue)) -> [state, ...] mapping built by state_alive_index) for an O(1) lookup, otherwise one is
    built from `states`. Unlike state_for it keeps EVERY run for the key (first-wins would hide a live duplicate),
    so "any live pid wins" across duplicate runs."""
    alive = alive or L.pid_alive
    if index is None:
        index = state_alive_index(states)
    return any(alive(s.get("pid")) for s in index.get((item[0], int(item[1])), ()))

def state_alive_index(states):
    """The one-pass (repo, int(issue)) -> [state, ...] index driver_alive shares: every run for the key is kept
    (first-wins, like state_index, would hide a live duplicate), and the (repo, int(issue)) key is canonicalized
    in the same place (str issue numbers normalize to int here)."""
    m = {}
    for _, s in states or []:
        repo, issue = s.get("repo"), s.get("issue")
        if repo is None or issue is None:
            continue
        m.setdefault((repo, int(issue)), []).append(s)
    return m

def _stalled_pr(repo, pr, cctx):
    """(issue, fail_at) when this open PR is a driver PR whose fix-up hand-off stalled, else None.
    Takes the per-check CheckContext (gh, clock, log, states) and unpacks the fields it uses."""
    gh, clock, states = cctx.gh, cctx.clock, cctx.states
    if L.DRIVER_MARK not in (pr.get("body") or ""): return None
    issues = _same_repo_issues(repo, pr)   # same-repo issues only
    if not issues or excluded(L.Item(repo, issues[0])) or excluded(L.Item(repo, pr["number"])): return None
    issue = issues[0]
    if driver_alive(states, L.Item(repo, issue)): return None   # any live pid wins across duplicate runs
    comments = issue_comments(repo, issue, gh)
    if fix_handoff_stalled(comments, None, clock()) is None: return None   # cheap: no stale FAIL, no commit lookup
    fail_at = fix_handoff_stalled(comments, head_commit_at(repo, pr, gh), clock())
    return (issue, fail_at) if fail_at is not None else None

@register
def fix_handoff_check(repos=REPOS, ctx=None, health=None):
    """Check 2: a driver PR whose review FAILed but whose fix-up hand-off never ran (cmdemo1-dashboard#1311: the FAIL
    went to the issue, the Pi fix never started, the PR sat idle). For each open PR carrying item_loop's DRIVER_MARK,
    read its closing issue's journal; when fix_handoff_stalled() says the latest FAIL is FIX_HANDOFF_MIN+ min old with
    no fix commit, no activity and no live driver for the item, post one flagged comment on the issue and on the PR (post_comment's guards apply:
    excluded items and live, progressing drivers are left alone). Read-only otherwise: it never relaunches anything."""
    cctx = _check_ctx(ctx)
    gh, clock, log, states = cctx.gh, cctx.clock, cctx.log, cctx.states
    result = PrCheckResult(kinds=("stalled",))
    for repo, pr in iter_open_prs(repos, gh, log, "watchdog fix-handoff", PR_LIST_FIELDS, result.failed):
        try:
            hit = _stalled_pr(repo, pr, cctx)
        except Exception as e:   # one bad response never hides the other PRs
            log("watchdog fix-handoff: %s PR #%s skipped: %s" % (repo, pr.get("number"), scrub(str(e)))); continue
        if not hit: continue
        issue, fail_at = hit
        body = stalled_body(repo, issue, pr["number"], fail_at, clock())
        if post_comment(L.Item(repo, issue), body, states, ctx=ctx):
            # the PR post rides on the issue post's guards (the item's state is keyed by issue, not PR number)
            post_comment(L.Item(repo, pr["number"]), body, states, ctx=ctx)
            log("watchdog fix-handoff: flagged %s#%s (PR #%s)" % (repo, issue, pr["number"]))
            result.add("stalled", f"{repo}#{issue}")
    return result.summary()

# ---------------------------------------------------------------- check 4: red default branch -> fix-forward issue + intake flag
GREEN_CONCLUSIONS = ("success", "skipped", "neutral")   # item_loop.st_main's green set
FIX_FORWARD = "fix-forward"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

def main_key(repo):
    """The red.json intake key for a repo's default branch (item_loop.st_main's key)."""
    return f"{repo} main"

def main_state(runs):
    """Check 4's pure rule over one head sha's push runs ([{id, name, status, conclusion}], any order): only the
    newest run (highest id) per workflow name counts. Returns ("red", [failed workflow names]) when a kept run
    failed, ("green", []) when there is a kept run and every kept run completed success/skipped/neutral, else
    ("unknown", []) -- no runs, a run in progress, cancelled, timed_out, action_required."""
    newest = {}
    for run in runs or []:
        name = run.get("name")
        if name not in newest or (run.get("id") or 0) > (newest[name].get("id") or 0): newest[name] = run
    kept = list(newest.values())
    failed = sorted(str(r.get("name")) for r in kept if r.get("conclusion") == "failure")
    if failed: return ("red", failed)
    if kept and all(r.get("status") == "completed" and r.get("conclusion") in GREEN_CONCLUSIONS for r in kept):
        return ("green", [])
    return ("unknown", [])

def head_runs(repo, gh):
    """(sha, runs) for the default-branch head: its sha, then that sha's push runs (st_main's query).
    The head commit lookup routes through gh_out; every failure keeps the 'default-branch head lookup
    failed: ' prefix (also on a non-zero rc with output), so gh_out's raise is re-raised prefixed."""
    try:
        out = gh_out(gh, ["api", f"repos/{L.ORG}/{repo}/commits/main", "--jq", ".sha"], "")
    except RuntimeError as e:
        raise RuntimeError("default-branch head lookup failed: " + str(e))
    sha = out.strip()
    if not SHA_RE.match(sha): raise RuntimeError("default-branch head lookup failed: " + out)
    runs = gh_json(gh, ["api", f"repos/{L.ORG}/{repo}/actions/runs?head_sha={sha}&event=push&per_page=50",
                        "--jq", "[.workflow_runs[]|{id,name,status,conclusion}]"], "gh api actions/runs")
    return sha, runs

def file_fix_forward(repo, key, what, gh, log):
    """One open `Fix forward: <key> is red` issue (label fix-forward, assignee the bot, scrubbed body), as the
    driver's fix_forward_issue files it. Returns True only when an issue was created; a failed open-issue lookup
    creates nothing."""
    full = f"{L.ORG}/{repo}"; title = f"Fix forward: {key} is red"
    try:
        titles = gh_json(gh, ["api", f"repos/{full}/issues?state=open&labels={FIX_FORWARD}&per_page=100",
                              "--jq", "[.[].title]"], "open fix-forward issue lookup")
    except Exception as e:
        log("watchdog red-main: %s: open fix-forward lookup failed, no issue filed: %s" % (repo, scrub(str(e)))); return False
    if title.lower() in {str(t).lower() for t in titles}: return False
    gh(["label", "create", FIX_FORWARD, "-R", full, "--color", "B60205", "--description", "Red main or environment; fix forward"])
    body = scrub(f"{what}.\n\nFound by the factory watchdog (check 4, red_main_check). Fix forward with a normal PR (plan "
                 "`fix_forward: true`); never re-run, re-pin or promote by hand, and never weaken a test or gate. Intake of "
                 "other items stays stopped until this is green.\n")
    with gh_body_file(body, "wd-issue-") as p:
        x = gh(["issue", "create", "-R", full, "--title", title, "--body-file", p, "--label", FIX_FORWARD, "--assignee", L.BOT])
    if x.returncode != 0:
        log("watchdog red-main: %s: issue create failed: %s" % (repo, scrub(x.stdout or ""))); return False
    return True

@register
def red_main_check(repos=REPOS, ctx=None, health=None):
    """Check 4: a red default branch stops intake and gets one fix-forward issue; a green one resumes intake.
    Per repo, main_state() over the head sha's push runs decides: red sets `<repo> main` in red.json (when not
    already set) and files one fix-forward issue (file_fix_forward); green clears that key; unknown changes
    nothing. Deploy keys are deploy_env_check's and never touched; no comment is posted; each repo's failure is
    logged (scrubbed) and the check never raises."""
    gh, clock, log = (ctx.gh, ctx.clock, ctx.log) if ctx is not None else (None, None, None)
    log = log or print; gh = gh or gh_subprocess
    acted = []
    for repo in repos:
        key = main_key(repo)
        try:
            sha, runs = head_runs(repo, gh)
            state, failed = main_state(runs)
            if state == "red":
                what = f"{', '.join(failed)} red at `{sha[:8]}` on the default branch"
                if key not in L.red_load():
                    L.red_set(key, what); acted.append(f"{repo} flagged")
                if file_fix_forward(repo, key, what, gh, log): acted.append(f"{repo} filed")
            elif state == "green" and key in L.red_load():
                L.red_clear(key); acted.append(f"{repo} cleared")
        except Exception as e:
            log("watchdog red-main: %s skipped: %s" % (repo, scrub(str(e))))
    return "ok" if not acted else "acted: " + ", ".join(acted)

# ---------------------------------------------------------------- check 6: bot-enhancements floor
ENH_LABELS = ("enhancement", "cursor-pi-lane")   # the two labels a bot enhancement issue carries
ENH_FLOOR = 3         # at least this many open enhancement issues across the repos
ENH_MAX_PER_RUN = 6   # never more issue creates than this in one run
PROJECT_NUMBER = 679  # organization project 679 (L.PROJECT is its node id)

@dataclass
class Enhancement:
    """One curated enhancement pool entry: the repo to file it in, its title, the real repo files it names and its
    body (which already carries a substantive refactoring research section, item_loop.research_ok)."""
    repo: str
    title: str
    files: list
    body: str

# The curated enhancement pool: Enhancement(repo, title, files, body). Every files entry is a real file in the repo,
# and every body already carries a substantive refactoring research section (item_loop.research_ok), so a filed
# enhancement never regresses to placeholder research.
ENHANCEMENTS = [
    Enhancement("cmdemo1-system", "Extract the timeout group-kill into one helper in runner.py", ["factory/pi/runner.py"],
     "The driver, run-task and everything else that runs a local command goes through runner.py's run_cmd, and the\n"
     "timeout path (SIGTERM, then SIGKILL to the whole process group, then re-reading whatever is still on the pipe)\n"
     "is written inline inside run_cmd's except block. This item pulls that sequence into one small helper so run_cmd\n"
     "stays one screen.\n\n"
     "## Refactoring research\n\n"
     "Read runner.py in full and traced every path through run_cmd's wait block.\n\n"
     "- factory/pi/runner.py already owns the process-group rules once (#817/#839: start_new_session, killpg, reap in\n"
     "  finally); the timeout branch is the only place the SIGTERM-then-SIGKILL-with-recommunicate sequence lives, and\n"
     "  it is nested four levels deep, which is why run_cmd's docstring has to explain it twice.\n"
     "- The sequence (kill the group, communicate with a short re-read, keep the collected output, re-raise\n"
     "  TimeoutExpired carrying it) has no caller-specific branching, so it is one helper taking the Popen and the\n"
     "  original TimeoutExpired and returning the collected output.\n"
     "- Nothing changes observably: same signals, same order, same collected output on the exception; run-task's rc\n"
     "  124 mapping and the driver's RuntimeError stay with the callers, as the module docstring requires.\n"
     "- Only factory/pi/runner.py is touched; the existing timeout tests keep passing because the public contract\n"
     "  (exception type, output) does not move.\n"),
    Enhancement("cmdemo1-system", "One helper for the REST list JSON parses in item_loop.py", ["factory/pi/item_loop.py"],
     "item_loop.py parses the same shape of GitHub CLI response in several places: a return-code check, then\n"
     "`json.loads(r.stdout or \"[]\")` in its own try/except. This item collects that into one small helper so a bad\n"
     "response is handled the same way everywhere the driver reads a list.\n\n"
     "## Refactoring research\n\n"
     "Grepped every `json.loads(r.stdout` site in the driver and read each call path.\n\n"
     "- factory/pi/item_loop.py parses a REST list the same way at least five times (the board lookup, the checks\n"
     "  lists, the open-issue title lookup, the workflow runs and the default-branch conclusion scan), each with its\n"
     "  own rc check and its own `json.loads(r.stdout or \"[]\")` in a try/except ValueError.\n"
     "- The variants differ only in what a bad stdout means: most read `[]`, while the board lookup parses an object\n"
     "  and maps its KeyError/TypeError itself, so the helper stays one line (parse-or-empty for lists) and the board\n"
     "  lookup keeps its own object parse.\n"
     "- One small helper returning the parsed list (or []) when the rc is 0 shrinks the list call sites to one line\n"
     "  each and moves the ValueError handling to one place.\n"
     "- Only factory/pi/item_loop.py is touched; what each call site receives does not change, so the driver's tests\n"
     "  keep passing unchanged.\n"),
    Enhancement("cmdemo1-system", "Split step 1 of operating-instructions.md into per-wake-type sections",
     ["factory/operating-instructions.md"],
     "The factory bot reads factory/operating-instructions.md on every wake, and step 1 (decide cheaply, end early)\n"
     "is one long numbered list in which the per-wake-type rules (issue-assigned, pr-merged backstop, CI nudge, Pi\n"
     "driver items) are nested prose inside the steps. This item pulls each wake type's decision rules into their own\n"
     "section so a rule change touches one place.\n\n"
     "## Refactoring research\n\n"
     "Read the file top to bottom and traced how the bot uses step 1 on each wake kind.\n\n"
     "- factory/operating-instructions.md's step 1 interleaves the cheap-exit order with the per-wake-type decisions,\n"
     "  and the Pi driver item block alone is a nested bullet tree inside list item 1.\n"
     "- The per-wake-type rules are stable and orthogonal to the cheap-exit order, so each can be its own section that\n"
     "  step 1 links to by name; the step list then states only the order (read the event, REST the item, board read,\n"
     "  sweep).\n"
     "- Nothing executable changes: the file is instructions, so the refactor is pure layout -- the same rules and the\n"
     "  same order, one section per wake type.\n"
     "- Only factory/operating-instructions.md is touched.\n"),
    Enhancement("cmdemo1-system", "One row per file in the factory/README.md table", ["factory/README.md"],
     "factory/README.md's table carries one row per top-level file, and the pi/ row is a single paragraph naming\n"
     "every module in the folder. This item gives each pi/ module its own line in that row so a new module gets a new\n"
     "line instead of a longer paragraph.\n\n"
     "## Refactoring research\n\n"
     "Read the README table and compared it with the files factory/pi/ actually holds.\n\n"
     "- factory/README.md's pi/ table cell is one paragraph naming gpu.py, setup.sh, health.sh, run-task,\n"
     "  usage-report, item_loop.py, its tests, scrub.py, runner.py and watchdog.py in running prose, so adding or\n"
     "  renaming a module means editing the middle of a sentence.\n"
     "- The paragraph already reads as a list (each module name followed by a short role), so it converts one-for-one\n"
     "  into sub-bullets inside the same table row: name, role, the issue reference it carries.\n"
     "- The other rows (operating-instructions.md, bootstrap.md) already fit one line each and stay as they are; the\n"
     "  table keeps its two columns, so nothing about how the docs cross-reference the README changes.\n"
     "- Only factory/README.md is touched.\n"),
    Enhancement("cmdemo1-system", "One API helper for the Octopus calls in keep-queued-tasks.ps1", ["scripts/keep-queued-tasks.ps1"],
     "scripts/keep-queued-tasks.ps1 turns Octopus's superseded-task cancellation off after every apply, and every\n"
     "Invoke-RestMethod in it re-passes the same auth headers. This item wraps the signed-in call in one small helper.\n\n"
     "## Refactoring research\n\n"
     "Read the script end to end and counted every Octopus API call it makes.\n\n"
     "- scripts/keep-queued-tasks.ps1 builds one $headers table (the Bearer token from the OCTOPUS_ACCESS_TOKEN\n"
     "  environment variable) at the top and passes -Headers $headers on every Invoke-RestMethod -- the project\n"
     "  lookup, the deployment settings GET/PUT, the runbook list and the runbook PUT -- so a header change would have\n"
     "  to touch each call site.\n"
     "- The calls differ only in verb and body (a GET returns a resource, the PUT sends ConvertTo-Json with\n"
     "  application/json), so one function taking uri, method and an optional body can own the headers, the content\n"
     "  type and the call, and each site shrinks to one line.\n"
     "- The token itself stays exactly where it is (read once into $headers at the top); the helper only carries it, so\n"
     "  nothing about how the script authenticates changes.\n"
     "- Only scripts/keep-queued-tasks.ps1 is touched.\n"),
]

def bot_enhancement_count(repos, gh, states=None):
    """Check 6's count, one REST call per repo: the open issues that carry both ENH_LABELS and the bot assignee\n"
    "(non-PR only), read as {number,title} lines. Only an item whose driver is not alive and progressing counts (an\n"
    "in-flight enhancement is not in the Todo queue and is left to its driver); the open titles from the same lookup\n"
    "are returned for the title dedupe. Returns (count, open titles lower-cased); raises RuntimeError on a failed\n"
    "lookup (the caller then files nothing, as file_fix_forward does on a failed lookup)."""
    states = states if states is not None else L.all_states()
    idx = state_index(states)   # the (repo, int(issue)) index built once from states
    total, titles = 0, set()
    for repo in repos:
        out = gh_out(gh, ["api", "--paginate", f"repos/{L.ORG}/{repo}/issues?state=open&labels={','.join(ENH_LABELS)}&assignee={L.BOT}&per_page=100",
                        "--jq", ".[] | select(.pull_request == null) | {number,title}"], "open enhancement issue lookup failed")
        for it in _json_lines(out):
            t = str(it.get("title") or "").strip()
            if t: titles.add(t.lower())
            if alive_progressing(state_for(states, L.Item(repo, it.get("number")), index=idx)):
                continue
            total += 1
    return total, titles

def file_enhancement(repo, title, body, gh, log):
    """Check 6's file: one open enhancement issue (labels ENH_LABELS, the bot assignee, the scrubbed body from a\n"
    "temp file, as file_fix_forward does), then its board item on organization project 679 in Todo: one project\n"
    "item-add for the new repo/issue and one project item-edit on the Status field, the same field args\n"
    "Driver.move_board_item uses. Returns the created issue number, or None when the create failed (nothing is filed\n"
    "twice)."""
    full = f"{L.ORG}/{repo}"
    with gh_body_file(scrub(body), "wd-enh-") as p:
        x = gh(["issue", "create", "-R", full, "--title", title, "--body-file", p]
               + [a for lbl in ENH_LABELS for a in ("--label", lbl)] + ["--assignee", L.BOT])
    if x.returncode != 0:
        log("watchdog bot-enhancements: %s: issue create failed: %s" % (repo, scrub(x.stdout or "")))
        return None
    url = (x.stdout or "").strip()
    m = re.search(r"/issues/(\d+)", url)
    if not m:
        log("watchdog bot-enhancements: %s: no issue number in the created URL: %s" % (repo, scrub(url)))
        return None
    number = int(m.group(1))
    a = gh(["project", "item-add", str(PROJECT_NUMBER), "--owner", L.ORG, "--url", url])
    if a.returncode != 0:
        log("watchdog bot-enhancements: %s#%s: project item-add failed: %s" % (repo, number, scrub(a.stdout or "")))
    e = gh(["project", "item-edit", "--project-id", L.PROJECT, "--url", url,
            "--field-id", L.STATUS_FIELD, "--single-select-option-id", L.STATUS["Todo"]])
    if e.returncode != 0:
        log("watchdog bot-enhancements: %s#%s: project item-edit failed: %s" % (repo, number, scrub(e.stdout or "")))
    return number

@register
def bot_enhancements_check(repos=REPOS, ctx=None, health=None):
    """Check 6: keep at least ENH_FLOOR open enhancement issues (labels ENH_LABELS, assigned to the bot) across the\n"
    "repos. bot_enhancement_count takes one REST lookup per repo and counts only items whose driver is not alive and\n    "progressing (an in-flight enhancement is left to its driver); the same lookup's titles feed the dedupe. Below the\n    "floor the check files up to min(ENH_MAX_PER_RUN, ENH_FLOOR - count) ENHANCEMENTS pool entries in order, skipping\n    "entries whose title is already open (case-insensitive, idempotent) and repos outside `repos`. Each file is\n    "wrapped: a failure is logged (scrubbed) and the next entry is tried. The check never posts comments (it logs, as\n    "file_fix_forward does), never writes state.json, never touches the EXCLUDED items, and never raises."""
    gh, clock, log = (ctx.gh, ctx.clock, ctx.log) if ctx is not None else (None, None, None)
    log = log or print; gh = gh or gh_subprocess
    try:
        count, titles = bot_enhancement_count(repos, gh)
    except Exception as e:
        log("watchdog bot-enhancements: open enhancement count failed, nothing filed: %s" % scrub(str(e)))
        return "ok"
    need = min(ENH_MAX_PER_RUN, ENH_FLOOR - count)
    if need <= 0:
        return "ok"
    filed = 0
    for e in ENHANCEMENTS:
        if filed >= need:
            break
        if e.repo not in repos or e.title.lower() in titles:
            continue
        try:
            n = file_enhancement(e.repo, e.title, e.body, gh, log)
        except Exception as ex:
            log("watchdog bot-enhancements: %s: file failed for %s: %s" % (e.repo, e.title, scrub(str(ex))))
            continue
        if n is not None:
            filed += 1
            log("watchdog bot-enhancements: filed %s#%s: %s" % (e.repo, n, e.title))
    return "filed: %d" % filed

# ---------------------------------------------------------------- check 3: own green, mergeable, unmerged PRs
OWN_PR_LIST_FIELDS = "number,author,headRefOid,mergeable,closingIssuesReferences"
RED_MARK = "<!-- watchdog-own-pr-red:%s -->"   # one flag per PR head SHA: a later head can be flagged again

def _same_repo_issues(repo, pr):
    """The same-repo issue numbers a PR closes, in closingIssuesReferences order. [] when the PR closes no same-repo issue."""
    return [i.get("number") for i in pr.get("closingIssuesReferences") or []
            if i.get("number") and (i.get("repository") or {}).get("name", repo) == repo]
JEFFREY_HOLD = "Not merging until Jeffrey confirms"   # a human hold: the watchdog never posts, lifts or merges past one
HOLD_FAIL = "Review: FAIL"
HOLD_BLOCKER = "Blocker:"
PASS_MARK = "Review: PASS"
REVIEW_DIFF_LIMIT = 24000
BODY_LIMIT = 8000   # the pr/issue body cut applied to both bodies in pi_review

class Comment:
    """A small value object for one journal comment: .body (str) and .at (datetime), plus the module
    marker predicates is_review_fail / is_heartbeat / is_pass for REVIEW_FAIL_HEAD, any QUIET_HEADS
    entry, or PASS_MARK."""
    def __init__(self, body, at):
        self.body = body
        self.at = at

    def is_review_fail(self):
        return self.body.startswith(REVIEW_FAIL_HEAD)

    def is_heartbeat(self):
        return any(self.body.startswith(h) for h in QUIET_HEADS)

    def is_pass(self):
        return PASS_MARK in self.body

def fail_body(label, findings):
    """The review-FAIL comment body check 3 posts on the closing issue and the PR after an independent FAIL."""
    return (f"Review \u2192 In Progress\n\nReview: FAIL (watchdog independent review on the {label}).\n\n"
            f"{scrub(findings)[:3000]}\n\nThe watchdog will not merge this PR until the findings are "
            "addressed with a new commit.")

def pass_body(label, pr_number, head_ref_oid):
    """The review-PASS comment body check 3 posts after squash-merging a passed independent review."""
    return (f"Review \u2192 Merged\n\nReview: PASS (watchdog independent review on the {label}). Squash-merged PR "
            f"#{pr_number} with --match-head-commit {str(head_ref_oid)[:8]} (the branch stays for the record).")   # the diff copy in the review prompt (any GPU may take it: size for the smallest)

def stalled_body(repo, issue, pr_number, fail_at, now):
    """The STALL_MARK comment body check 2 (fix_handoff_check) posts on the issue and the PR when a driver PR's
    fix-up hand-off stalled: the review FAILed `mins` (now - fail_at, whole minutes) ago at fail_at's UTC stamp
    and no fix commit reached PR #pr_number since, with no driver activity and no live driver. Byte-identical to
    what fix_handoff_check built inline; the posted body is scrubbed by post_comment."""
    mins = int((now - fail_at).total_seconds() // 60)
    return (f"{STALL_MARK}\nFix-up hand-off stalled: the review FAILed {mins} min ago "
            f"({fail_at.strftime('%Y-%m-%d %H:%M UTC')}) and no fix commit reached PR #{pr_number} since, with no "
            "driver activity and no live driver. The factory bot should resume the driver or take the fix over; "
            "nothing merges until a review passes.")

def red_body(head_ref_oid, names):
    """The RED_MARK flag-comment body own_pr_red_check posts on the PR when its required checks are red: the
    RED_MARK for the PR's headRefOid, the sorted failing check names (or (none listed)), and the resume/take-over
    line. Byte-identical to what _own_pr_red built inline; the posted body is still scrubbed by post_comment."""
    mark = RED_MARK % head_ref_oid
    return (mark + "\n" +
            "Failing required checks: " + (", ".join(names) if names else "(none listed)") + "\n" +
            "The driver should resume this item at its CI stage (item-loop start --resume) or a human should take the fix over.")

def green_pr_hold(comments, head_at):
    """Check 3's pure rule: the hold on a green, mergeable, unmerged bot PR. `comments` is the PR's journal
    (the PR's own comments plus the closing issue's, [{"body", "created_at"}], any order); `head_at` the newest
    commit time on the PR head (or None). Returns ("jeffrey" | "fail" | "blocker", comment) -- the comment that
    holds the merge -- or None when the PR may be reviewed and merged:
    - `Not merging until Jeffrey confirms` holds unconditionally (only Jeffrey lifts it, and no commit or PASS
      comment clears it);
    - a `Review: FAIL` or `Blocker:` holds while unaddressed: no commit has reached the PR head after it and no
      `Review: PASS` comment came after it."""
    cs = _sorted_comments(comments)
    for c in cs:
        if JEFFREY_HOLD in c.body: return ("jeffrey", c)
    hold = None
    for c in cs:
        if HOLD_FAIL in c.body or HOLD_BLOCKER in c.body:
            if hold is None or c.at > hold.at: hold = c
    if hold is None: return None
    for c in cs:
        if c is not hold and c.at > hold.at and c.is_pass(): return None
    if head_at is not None and _ts(head_at) > hold.at: return None   # a commit after the hold: addressed
    return ("fail" if HOLD_FAIL in hold.body else "blocker", hold)

def author_gpus(states, item, index=None):
    """The GPUs a watchdog review must avoid for this item: the driver's recorded GPU plus every GPU that ran an
    authoring call (item_loop's author-gpus rule). [] when the item has no recorded state (author unknown: any
    healthy GPU is offered, and the pick is logged). Pass the check's prebuilt `index` (state_index(states)) for
    an O(1) lookup; the index is built from the same `states`, so they cannot drift apart."""
    st = state_for(states, item, index)
    gs = [st.get("gpu")] + list(st.get("author_gpus") or [])
    return [g for g in dict.fromkeys(gs) if g in G.GPUS]

def pi_review(repo, pr, issue, gpu, gh=None, runner=None):
    """Check 3's default review: one Pi task through run-task on `gpu` (the caller picked a non-author GPU). The
    prompt carries the issue, the PR body and the scrubbed diff; Pi changes no files, writes one bullet per
    problem to the findings file and ends its reply with PASS or FAIL. Returns the bare (result, findings) pair:
    the check feeds it through item_loop.review_verdict, so a result that is not PASS/FAIL (timeout, exit N) is
    an INFRA failure, never a code FAIL."""
    gh = gh or gh_subprocess
    runner = runner or (lambda cmd, **kw: subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                                                         stderr=subprocess.STDOUT, **kw))
    full = f"{L.ORG}/{repo}"
    def _body(r):
        """The `--json body` payload of one pr/issue view: the "body" field (a list-of-one-object or dict
        shape are both tolerated), or "" on a non-zero exit or any bad/absent body (a non-JSON parse or a
        non-dict payload)."""
        if r.returncode != 0: return ""
        try:
            d = json.loads(r.stdout or "{}")
            if isinstance(d, list): d = d[0] if len(d) == 1 else {}
            if not isinstance(d, dict): return ""
            return str(d.get("body") or "")
        except ValueError:
            return ""
    pr_body = scrub(_body(gh(["pr", "view", str(pr), "-R", full, "--json", "body"]))[:BODY_LIMIT])
    issue_body = scrub(_body(gh(["issue", "view", str(issue), "-R", full, "--json", "body"]))[:BODY_LIMIT]) \
        if issue is not None else ""
    full_diff = scrub((gh(["pr", "diff", str(pr), "-R", full]).stdout or ""))
    diff = full_diff[:REVIEW_DIFF_LIMIT]
    # When the diff is truncated, name the file(s) the cut leaves out: every file whose `diff --git` header
    # starts at or after the limit (entirely past) plus the file whose region the cut falls in (the last header
    # before the cut whose next header is after it). The note is one line right after the closing ```diff fence.
    trunc_note = ""
    if len(full_diff) > REVIEW_DIFF_LIMIT:
        hdrs = [(m.start(), m.group(1)) for m in re.finditer(r"^diff --git a/\S+ b/(\S+)$", full_diff, re.MULTILINE)]
        left_out = []
        for i, (pos, fname) in enumerate(hdrs):
            next_pos = hdrs[i + 1][0] if i + 1 < len(hdrs) else len(full_diff)
            if pos >= REVIEW_DIFF_LIMIT or next_pos > REVIEW_DIFF_LIMIT:
                left_out.append(fname)
        if left_out:
            trunc_note = (f"\nNOTE: the diff above is truncated at REVIEW_DIFF_LIMIT ({REVIEW_DIFF_LIMIT} chars); "
                          f"the cut leaves out: {', '.join(left_out)}. The truncation itself is not a finding.")
        else:
            trunc_note = (f"\nNOTE: the diff above is truncated at REVIEW_DIFF_LIMIT ({REVIEW_DIFF_LIMIT} chars); "
                          "the cut leaves out no named file. The truncation itself is not a finding.")
    with tempfile.TemporaryDirectory(prefix="wd-review-") as d:
        out = os.path.join(d, "independent-review.md")
        prompt = (f"Independent code review of {full} PR #{pr} (watchdog check 3). You did not write this code. "
                  "Change NO files.\n\n"
                  + (f"The issue:\n{issue_body}\n\n" if issue_body else "")
                  + f"The PR body:\n{pr_body}\n\n"
                  + f"Diff against the default branch:\n```diff\n{diff}\n```"
                  + trunc_note + "\n\n"
                  "Check: every criterion is met by the code and its tests; tests are real (none skipped, deleted or "
                  "weakened); the repository's AGENTS.md / CLAUDE.md rules hold; the code is easy to read (names, small "
                  "methods, no duplication); no secret, credential or production-setup change. Write one bullet per "
                  f"problem to {out} (or `- No findings.`). End your reply with PASS when there is no blocking problem, "
                  "otherwise FAIL.")
        pf = os.path.join(d, "prompt.md")
        open(pf, "w").write(scrub(prompt))
        r = runner([os.path.join(L.HERE, "run-task"), "--run-dir", d, "--cwd", d,
                    "--task", f"watchdog-review-{repo}-{pr}", "--prompt-file", pf, "--gpu", gpu,
                    "--timeout", str(G.PI_TASK_TIMEOUT_S)], timeout=G.PI_TASK_TIMEOUT_S + 600)
        rec = {}
        for line in (r.stdout or "").splitlines():
            try: rec = json.loads(line)
            except ValueError: continue
        findings = scrub(open(out).read()) if os.path.exists(out) else None
        return rec.get("result"), findings   # the bare pair: the caller maps it through L.review_verdict

def comment_issue_and_pr(repo, issue, pr_number, body, cctx=None):
    """The repeated post-on-issue-then-PR sequence of check 3's comment paths: post `body` on the closing issue
    (when there is one) and then on the PR, each through post_comment's guards (a failed or withheld issue post
    is not retried on the PR, exactly as the inline sequence behaved). Takes the per-check CheckContext (gh,
    clock, log, states) or builds one when `cctx` is None; at the post_comment boundary it builds the
    WatchdogContext post_comment's pinned ctx contract needs
    (WatchdogContext(gh, clock, log, states)). Returns True only when the issue post landed (the PR post is
    best-effort in that case)."""
    cctx = cctx or CheckContext()
    wdctx = WatchdogContext(gh=cctx.gh, clock=cctx.clock, log=cctx.log, states=cctx.states)
    if issue is not None:
        if not post_comment(L.Item(repo, issue), body, wdctx.states, ctx=wdctx):
            return False
        post_comment(L.Item(repo, pr_number), body, wdctx.states, ctx=wdctx)   # the PR post rides on the issue post's guards
        return True
    return post_comment(L.Item(repo, pr_number), body, wdctx.states, ctx=wdctx) is not None

@dataclass
class OwnPrGuardSpec:
    """The shared own-PR guard specification (used by check 3 and the red check): .ok is True exactly when the
    shared guards passed, in order (the PR author must be L.BOT; the PR number or its same-repo closing issue
    must not be excluded(); the closing issue must not have a live driver, driver_alive), and .issue is the
    same-repo closing issue number, or None (always None when a guard failed; also None for a passed PR that
    closes no same-repo issue). The check-3-only mergeable guard and the red-check-only wip_full/RED guards are
    deliberately not part of this spec."""
    ok: bool
    issue: object = None   # int (the same-repo closing issue number) or None

def own_pr_guard_spec(repo, pr, states):
    """The shared own-PR guard order for one open PR, evaluated in order: the PR author must be the bot
    (L.BOT); the PR number or its same-repo closing issue must not be excluded(); the closing issue must not
    have a live driver (driver_alive: any live pid wins across duplicate runs). Returns an OwnPrGuardSpec
    carrying the same-repo closing issue number or None; check 3 (the mergeable guard) and the red check
    (the WIP-full and RED guards) add their own guards on top of this shared spec."""
    if (pr.get("author") or {}).get("login") != L.BOT: return OwnPrGuardSpec(False)
    issues = _same_repo_issues(repo, pr)
    issue = issues[0] if issues else None
    if excluded(L.Item(repo, pr["number"])) or (issue is not None and excluded(L.Item(repo, issue))):
        return OwnPrGuardSpec(False)
    if issue is not None and driver_alive(states, L.Item(repo, issue)):   # a live driver owns the PR (check 2's rule); any live pid wins
        return OwnPrGuardSpec(False)
    return OwnPrGuardSpec(True, issue)

GuardSpec = collections.namedtuple("GuardSpec", "issue guards_passed")

def _own_pr_guard_spec(repo, pr, states):
    """Check 3's gh-free guards as a GuardSpec: the shared own-PR guard spec (own_pr_guard_spec -- bot author,
    not excluded, no live driver) plus the check-3-only mergeable guard (the PR must be mergeable). Carries
    .issue (the same-repo closing issue number, or None when the PR closes no same-repo issue) plus
    .guards_passed (True exactly when every guard passed). Unlike _own_pr_guards' bare None, the flag lets the
    caller tell a failed guard apart from a guard-passed PR that closes no same-repo issue."""
    spec = own_pr_guard_spec(repo, pr, states)
    if not spec.ok or pr.get("mergeable") != "MERGEABLE": return GuardSpec(None, False)
    return GuardSpec(spec.issue, True)

def _own_pr_guards(repo, pr, states):
    """Check 3's gh-free guards for one open PR: the guard specification's issue, or None when a guard failed
    (the caller skips the PR: it is not an own bot PR, not mergeable, excluded, or owned by a live driver).
    Note it is also None for a guard-passed PR that closes no same-repo issue (see _own_pr_guard_spec's flag)."""
    return _own_pr_guard_spec(repo, pr, states).issue

def checks_green(repo, pr, gh):
    """Check 3's green guard, the one gh call _own_pr_guards leaves out: the PR's required checks must be green
    (item_loop's MergeGate)."""
    cs = gh_json(gh, ["pr", "checks", str(pr["number"]), "-R", f"{L.ORG}/{repo}", "--json", "name,bucket"], "gh pr checks failed")
    return L.MergeGate(cs, L.REQUIRED.get(repo)).green()

def _own_pr_hold(repo, pr, issue, gh):
    """Check 3's two-pass green_pr_hold resolution for one open PR: the PR's journal (its own comments plus the
    closing issue's, when there is one) is judged with no commit time first, and only a non-jeffrey hold
    (a `Review: FAIL` or `Blocker:` that a commit can address) re-runs the rule with the head commit's committer
    time (head_commit_at, one REST call -- jeffrey holds are unconditional and never re-judged). Returns the
    hold (green_pr_hold's (kind, comment) pair) or None when the PR may be reviewed and merged."""
    comments = issue_comments(repo, pr["number"], gh)
    if issue is not None: comments += issue_comments(repo, issue, gh)
    hold = green_pr_hold(comments, None)
    if hold is not None and hold[0] != "jeffrey":   # only FAIL / Blocker holds can be addressed by a commit
        hold = green_pr_hold(comments, head_commit_at(repo, pr, gh))
    return hold

def _reviewer_gpu_pick(authors, up, busy):
    """Check 3's reviewer-GPU pick: the first healthy, non-busy non-author reviewer GPU (G.reviewer_gpus' order)
    or None when no such GPU is free (the caller logs the wait)."""
    rv = [g for g in G.reviewer_gpus(authors, up) if g not in busy]
    return rv[0] if rv else None

def _own_pr_verdict_action(repo, pr, issue, gpu, verdict, cctx):
    """Check 3's verdict-action branches for one reviewed PR: an INFRA verdict waits (nothing about the code:
    no action, no comment, the next pass retries); a FAIL verdict posts the review-FAIL comment on the closing
    issue and the PR (comment_issue_and_pr) and returns 'review-fail'; a PASS verdict squash-merges with
    --match-head-commit (item_loop.merge_args: never --delete-branch) and, when the merge succeeds, posts the
    review-PASS comment on the issue and the PR (comment_issue_and_pr) and returns 'merged' -- a failed merge
    waits (the next pass retries; a failed merge is not an action that gets a comment). Takes the per-check
    CheckContext (gh, clock, log, states) and forwards it to comment_issue_and_pr, which builds the
    WatchdogContext at the post_comment boundary."""
    gh, states, clock, log = cctx.gh, cctx.states, cctx.clock, cctx.log
    states = states if states is not None else L.all_states()
    label = G.GPUS[gpu]["label"]
    if verdict.is_infra:
        log("watchdog own-prs: %s PR #%s review infra failure on %s: %s"
            % (repo, pr["number"], gpu, scrub(verdict.findings)[:300]))
        return "wait"   # nothing about the code: no action, no comment, the next pass retries
    if verdict.is_fail:
        body = fail_body(label, verdict.findings)
        if comment_issue_and_pr(repo, issue, pr["number"], body, cctx):
            log("watchdog own-prs: %s PR #%s review FAIL on %s" % (repo, pr["number"], gpu))
        return "review-fail"
    m = gh(L.merge_args(f"{L.ORG}/{repo}", pr["number"], pr["headRefOid"]))   # squash, --match-head-commit, never --delete-branch
    if m.returncode != 0:
        log("watchdog own-prs: merge of %s PR #%s failed: %s" % (repo, pr["number"], scrub(m.stdout or "")))
        return "wait"   # the next pass retries; a failed merge is not an action that gets a comment
    body = pass_body(label, pr["number"], pr["headRefOid"])
    comment_issue_and_pr(repo, issue, pr["number"], body, cctx)
    log("watchdog own-prs: merged %s PR #%s after an independent review on %s" % (repo, pr["number"], gpu))
    return "merged"

def _own_pr_review_merge_tail(repo, pr, issue, cctx, review, index=None):
    """Check 3's review-through-merge tail for one guard-passed, checks-green, unheld PR: pick the reviewer GPU
    (author_gpus + G.reviewer_gpus, avoiding the busy GPUs -- a no-free-GPU case logs the wait and waits), run the
    review (pi_review's bare (result, findings) pair or a ReviewVerdict, mapped through L.review_verdict), then act
    on the verdict via _own_pr_verdict_action. Takes the per-check CheckContext (gh, clock, log, states, up, busy)
    and reads the `index` (state_index) for an O(1) lookup. Returns 'merged', 'review-fail' or 'wait'."""
    states, gh, clock, log = cctx.states, cctx.gh, cctx.clock, cctx.log
    authors = author_gpus(states, L.Item(repo, issue), index=index) if issue is not None else []
    rv = _reviewer_gpu_pick(authors, cctx.up, cctx.busy)
    if rv is None:
        log("watchdog own-prs: %s PR #%s waits: no healthy non-author GPU free (authors %s)"
            % (repo, pr["number"], ", ".join(authors) or "unknown"))
        return "wait"
    v = review(repo, pr["number"], issue, rv)
    verdict = v if isinstance(v, L.ReviewVerdict) else L.review_verdict(*v)   # a bare (result, findings) pair takes the INFRA rule
    return _own_pr_verdict_action(repo, pr, issue, rv, verdict, cctx)

def _own_pr(repo, pr, cctx, review, index=None):
    """Check 3 for one open PR. Takes the per-check CheckContext (gh, clock, log, states, up, busy) and forwards
    it (plus the `index`, state_index) to the helpers. Returns 'merged', 'review-fail', 'wait' or None (not an own
    bot PR / not green / held / left to the driver): a comment lands only on 'merged' and 'review-fail', through
    post_comment's guards (excluded items and live, progressing drivers are never commented on)."""
    states, gh = cctx.states, cctx.gh
    spec = _own_pr_guard_spec(repo, pr, states)
    if not spec.guards_passed:
        # a failed guard (not an own bot PR, not mergeable, excluded, or owned by a live driver): skip the PR;
        # issue is None only here and when every guard passed but the PR closes no same-repo issue (it continues)
        return None
    issue = spec.issue
    if not checks_green(repo, pr, gh): return None
    hold = _own_pr_hold(repo, pr, issue, gh)
    if hold is not None:
        cctx.log("watchdog own-prs: %s PR #%s held (%s): %s" % (repo, pr["number"], hold[0], scrub(hold[1].body[:200])))
        return None
    return _own_pr_review_merge_tail(repo, pr, issue, cctx, review, index=index)

def own_green_prs_check(repos=REPOS, ctx=None, health=None, review=None):
    """Check 3: an own (cm-ai-ops-bot) PR that is green, mergeable and unmerged gets the independent Pi review on
    a healthy GPU other than the author's, and is squash-merged with --match-head-commit (item_loop.merge_args:
    never --delete-branch) only on PASS. Every hard rule holds: excluded items (NEVER_MERGE -- workorders PR 1918 --
    and HANDS_OFF, plus #652 / #1672) are never merged or commented on; a `Not merging until Jeffrey confirms`
    comment, or an unaddressed `Review: FAIL` / `Blocker:` in the PR's journal, skips the PR; items with a live
    driver are left to the driver (check 2's rule: a running driver is never raced, however stale its progress); a
    comment lands only when the check acted. One bad PR never hides the others; the check never raises."""
    review = review or pi_review
    up = G.available(health())
    states = ctx.states if ctx is not None and ctx.states is not None else L.all_states()
    index = ctx.index if ctx is not None and ctx.index is not None else state_index(states)   # the (repo, int(issue)) index, built once from states, reused by every point lookup in this check
    busy = L.busy_gpus(states, alive=L.pid_alive)
    cctx = _check_ctx(ctx, up=up, busy=busy)
    result = PrCheckResult(kinds=("acted", "waiting"))
    for repo, pr in iter_open_prs(repos, cctx.gh, cctx.log, "watchdog own-prs", OWN_PR_LIST_FIELDS, result.failed):
        try:
            a = _own_pr(repo, pr, cctx, review, index=index)
        except Exception as e:
            cctx.log("watchdog own-prs: %s PR #%s skipped: %s" % (repo, pr.get("number"), scrub(str(e)))); continue
        if a in ("merged", "review-fail"): result.add("acted", f"{repo} PR #{pr['number']} ({a})")
        elif a == "wait": result.add("waiting", f"{repo} PR #{pr['number']}")
    return result.summary()

# ---------------------------------------------------------------- check: flag own PRs whose required check is red
# Not registered (no @register): it runs only via run_checks(own_prs=True) / the `run-own-prs` CLI / the
# driver-exit hook's full set. It never launches or resumes a driver, never writes state.json, and never edits
# run dirs. It posts at most one flag comment per PR head SHA.

def _own_pr_red(repo, pr, ctx, index=None):
    """Flag one own (cm-ai-ops-bot) PR whose required checks are red, posting one comment per head SHA.
    Returns 'flagged' when a comment was posted, None otherwise. Takes the per-check CheckContext (gh, clock,
    log, states) in the ctx position and unpacks the fields it uses; at the post_comment boundary it builds
    the WatchdogContext post_comment's pinned ctx contract needs (gh, clock, log, states and the optional
    prebuilt `index` for post_comment's O(1) lookup). Guards (in order):
    - the PR author must be the bot;
    - the PR or its closing issue must not be excluded (NEVER_MERGE, HANDS_OFF, #652, #1672);
    - the closing issue must not have a live driver (any live pid wins across duplicate runs); the repo must not be
      WIP-full; the required checks must be RED (MergeGate.required_state); the head SHA must not already carry a
      RED_MARK comment."""
    gh, states, clock, log = ctx.gh, ctx.states, ctx.clock, ctx.log
    states = states if states is not None else L.all_states()
    spec = own_pr_guard_spec(repo, pr, states)   # the shared own-PR guard order (bot author, not excluded, no live driver)
    if not spec.ok: return None
    issue = spec.issue
    if issue is not None and wip_full(states, repo): return None
    cs = gh_json(gh, ["pr", "checks", str(pr["number"]), "-R", f"{L.ORG}/{repo}", "--json", "name,bucket,link"], "gh pr checks failed")
    if L.MergeGate(cs, L.REQUIRED.get(repo)).required_state() != L.CheckState.RED: return None
    mark = RED_MARK % pr["headRefOid"]
    comments = issue_comments(repo, pr["number"], gh)
    if any(mark in (c.get("body") or "") for c in comments): return None
    names = sorted(n for n, b in L.latest_attempt(cs).items() if L.bucket_red(b))
    body = red_body(pr['headRefOid'], names)
    wdctx = WatchdogContext(gh=gh, clock=clock, log=log, states=states, index=index)
    if post_comment(L.Item(repo, pr["number"]), body, wdctx.states, ctx=wdctx):
        return "flagged"
    return None

def own_pr_red_check(repos=REPOS, ctx=None, health=None):
    """Flag own (cm-ai-ops-bot) PRs whose required checks are red, posting one comment per head SHA.
    Run via run_checks(own_prs=True) / the `run-own-prs` CLI / the driver-exit hook's full set; not registered,
    so plain `run` does not post comments. Every hard rule holds: excluded items (NEVER_MERGE, HANDS_OFF, #652,
    #1672) are left alone; a live driver for the closing issue is left alone; a WIP-full repo is left alone; a
    head SHA that already carries a RED_MARK comment is not flagged again. It never launches or resumes a driver,
    never writes state.json, and never edits run dirs. One bad PR never hides the others; the check never raises."""
    cctx = _check_ctx(ctx)
    result = PrCheckResult(kinds=("flagged",))
    for repo, pr in iter_open_prs(repos, cctx.gh, cctx.log, "watchdog own-pr-red", OWN_PR_LIST_FIELDS, result.failed):
        try:
            a = _own_pr_red(repo, pr, cctx)
        except Exception as e:
            cctx.log("watchdog own-pr-red: %s PR #%s skipped: %s" % (repo, pr.get("number"), scrub(str(e)))); continue
        if a == "flagged": result.add("flagged", f"{repo} PR #{pr['number']}")
    return result.summary()

# ---------------------------------------------------------------- CLI: run every check once (the same entry the driver-exit hook uses)
def main(argv=None):
    ap = argparse.ArgumentParser(prog="watchdog.py",
        description="Shared factory watchdog checks (scope: %s)." % ", ".join(REPOS))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run every registered check once and print the result list as JSON")
    sub.add_parser("run-own-prs", help="run the registered checks plus check 3 (own green PRs) once, as the driver-exit hook does")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        print(json.dumps(run_checks(), indent=1))
    elif a.cmd == "run-own-prs":
        print(json.dumps(run_checks(own_prs=True), indent=1))
    return 0

if __name__ == "__main__":
    sys.exit(main())
