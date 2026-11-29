"""Shared fakes for the item_loop test modules (test_item_loop.py and
test_item_loop_process_group.py, #1021). Pure fakes and fixtures -- no tests here,
so `unittest discover -p "test_*.py"` does not collect this file (its name does not
start with `test_`). Both test modules import the fakes they need from here; neither
imports the other, which keeps the re-export of the moved classes in test_item_loop.py
free of a circular import. Not a test module -- imported by the test_item_loop*.py files."""
import contextlib, os, sys, tempfile
from dataclasses import dataclass, field
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L

PLAN = {"repo": "cmdemo1-workorders", "issue": 1, "branch": "cm-ai-ops-bot/1-x", "files": ["src/A.cs"],
        "criteria": [{"text": "A works", "evidence_cmd": "dotnet test --filter A"}],
        "tasks": [{"name": "t1", "prompt": "Write test A"}], "verify_cmd": "dotnet build", "pr_title": "A"}

@contextlib.contextmanager
def fake_home():
    """Create a TemporaryDirectory, set L.HOME to it, yield the path, restore on exit."""
    old = L.HOME
    with tempfile.TemporaryDirectory() as td:
        L.HOME = td
        try:
            yield td
        finally:
            L.HOME = old

@contextlib.contextmanager
def fake_modules(swaps):
    """Shared save/swap/restore: `swaps` maps (module, "attribute") to the value it holds for the block --
    fake_modules({(L, "HOME"): home, (W.time, "sleep"): lambda s: None}) -- and puts every original value back in a
    finally, in reverse order, whether the block raises or not. The one replacement for the
    `old = X.a; X.a = fake; try: ... finally: X.a = old` scaffolding (#940); it covers any attribute of any module,
    so a test can patch item_loop and watchdog in one line, which fake_home and patched_driver_env cannot.
    An attribute that does not already exist raises AttributeError instead of being created, so a typo fails loudly."""
    old = [(obj, name, getattr(obj, name)) for obj, name in swaps]
    try:
        for (obj, name), value in swaps.items():
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in reversed(old):
            setattr(obj, name, value)

class PromptMentions:   # mixin for prompt tests (moved out of test_item_loop.py, #1027): every phrase the prompt must name, on one line, needle named on failure
    def assert_mentions(self, text, *needles):
        for n in needles: self.assertIn(n, text, n)

def item(key, repo=None, gpu=None, stage=None, pid=None, resume_stage=None, status=None):
    """One (key, state-dict) tuple of the box-state shape BoxState.items()/busy_gpus/repo_wip consume.
    Only the fields given (not None) land in the state dict, so a call reads as the fields the test cares about."""
    s = {}
    for name, v in (("repo", repo), ("gpu", gpu), ("stage", stage), ("pid", pid),
                    ("resume_stage", resume_stage), ("status", status)):
        if v is not None: s[name] = v
    return key, s

def box(*items):
    """A list of the (key, state-dict) tuples from item(...) -- the `states` argument of busy_gpus/repo_wip."""
    return list(items)

def make_driver(issue=1, repo="cmdemo1-workorders", dry_run=True, **kw):
    """Create a standard test Driver; dry_run is explicit so callers can opt out."""
    return L.Driver(repo, issue, dry_run=dry_run, **kw)

def item_state(**kw):
    """ObjectMother for one item's box state: the state dict that is the second element of the [(key, state)] lists the Concurrency tests in test_item_loop.py pass to L.busy_gpus / L.repo_wip / L.wip_counting (and, bare, to L.wip_counting in test_held_item_in_active_stage_does_not_count). Accepts any state key (repo, gpu, stage, pid, resume_stage, status, issue, ...) and returns dict(kw)."""
    return dict(kw)

HDR = '{"type": "session", "id": "s1"}'                                  # Pi session records (one JSON object per line)
USER = '{"type": "message", "message": {"role": "user", "content": "do it"}}'
ASSISTANT = '{"type": "message", "message": {"role": "assistant", "usage": {"input": 1, "output": 1}}}'

def scripted_sh(replies):
    """sh replacement for git/gh steps: a reply key is a command word or a run of consecutive words ('merge-base',
    'diff --cached', 'rev-parse', 'create') matched against the argv only, never against a commit message or a
    branch name. The first matching key answers; its value is the stdout, or a (returncode, stdout) pair when the
    command must fail. Every command is recorded in the callable's .calls list. A `Command` value object is
    unwrapped to its argv for matching and recording (cmdemo1-system#947)."""
    calls = []
    def sh(cmd, **k):
        argv = cmd.argv if isinstance(cmd, L.Command) else cmd
        calls.append(list(argv))
        words_argv = argv.split() if isinstance(argv, str) else [str(x) for x in argv]
        for key, reply in replies.items():
            words = key.split()
            if any(words_argv[i:i + len(words)] == words for i in range(len(words_argv) - len(words) + 1)):
                rc, stdout = reply if isinstance(reply, tuple) else (0, reply)
                return L.subprocess.CompletedProcess(argv, rc, stdout, "")
        return L.subprocess.CompletedProcess(argv, 0, "", "")
    sh.calls = calls
    return sh

@contextlib.contextmanager
def patch_run(fake):
    """Install `fake` as BOTH subprocess entry points item_loop could use -- L.subprocess.run and the shared
    item_loop.run_cmd (#839) -- for the block, restoring both in `finally`. A gh fake written against either one keeps
    working when Driver.sh moves to the other. `fake` is called the way both callers call it: the command positionally,
    plus whatever of cwd/timeout/env/stdout/stderr/text/shell the caller passes as keywords."""
    old_run, old_run_cmd = L.subprocess.run, L.run_cmd
    L.subprocess.run = L.run_cmd = fake
    try:
        yield fake
    finally:
        L.subprocess.run, L.run_cmd = old_run, old_run_cmd

@dataclass
class GhCall:
    """A recorded gh (or sh) call: the positional args it was handed -- a list for fake_gh, or a single str/Command
    for the gh_recorder case -- plus its kwargs. `arg_value(flag)` returns the value following `flag` in the args,
    raising ValueError if the flag is absent."""
    args: object
    kwargs: dict = field(default_factory=dict)
    @property
    def cmd(self) -> object:
        """The raw command the runner was handed, uncoerced: a `Command` value object stays a `Command`, a list
        stays a list, a str stays a str. The `args` field exposed under the name the gh_recorder tests read."""
        return self.args
    def arg_value(self, flag) -> str:
        argv = self.args
        if isinstance(argv, L.Command):
            argv = argv.argv
        elif isinstance(argv, str):
            argv = argv.split()
        if not isinstance(argv, (list, tuple)):
            raise ValueError(f"flag {flag!r} not present in args {self.args!r}")
        argv = [str(x) for x in argv]
        for i, w in enumerate(argv):
            if w == flag and i + 1 < len(argv):
                return argv[i + 1]
        raise ValueError(f"flag {flag!r} not present in args {self.args!r}")

class GhRecorder:
    """A callable gh/sh stand-in whose `.calls` is a list of GhCall. Answers rc 0. A `Command` value object is
    unwrapped to its argv for the CompletedProcess."""
    def __init__(self):
        self.calls = []
    def __call__(self, cmd, **k):
        self.calls.append(GhCall(args=cmd, kwargs=k))
        return L.subprocess.CompletedProcess(getattr(cmd, "argv", cmd), 0, "", "")

def fake_gh(dispatch):
    """Gh mock: returns a callable `gh(*a, **k)` whose `.calls` list holds a GhCall per call and answers from
    `dispatch`, a dict mapping a tuple of leading positional args (e.g. `('api',)`, `('issue','create')`,
    `('pr','list')`, `('pr','create')`) to either a `(returncode, stdout)` pair or a string stdout (rc 0).
    The first dispatch key that is a prefix of the positional args wins; if no key matches, returns rc 0, stdout ''."""
    calls = []
    def gh(*a, **k):
        calls.append(GhCall(args=list(a), kwargs=dict(k)))
        for key, reply in dispatch.items():
            if len(key) <= len(a) and tuple(a[:len(key)]) == key:
                rc, stdout = reply if isinstance(reply, tuple) else (0, reply)
                return L.subprocess.CompletedProcess(("gh",) + a, rc, stdout, "")
        return L.subprocess.CompletedProcess(("gh",) + a, 0, "", "")
    gh.calls = calls
    return gh

def gh_recorder():
    """GhChokepoint's #828 recorder, shared with the process-group tests (#1021): a GhRecorder whose `.calls` is a
    list of GhCall for every (cmd, kwargs) the runner is handed, answering rc 0."""
    return GhRecorder()

def driver_with_gh(dispatch, **driver_kw):
    """A make_driver with its d.gh set to fake_gh(dispatch); returns (driver, recorder) where recorder is the fake
    whose `.calls` is a list of GhCall."""
    d = make_driver(**driver_kw)
    d.gh = fake_gh(dispatch)
    return d, d.gh
