#!/usr/bin/env python3
"""Tests of the Stages mixin (S.Stages) in stages.py. Shape tests: the early stages (gpu, pickup, research,
implement, local-verify) as methods st_gpu, st_pickup, st_research, st_implement, st_local_verify plus the private
helpers _gpu_intake_check, _gpu_wip_check, _gpu_free_check, _research_in_scope_refactors, _local_verify_dry_done and
the research_prompt, and the dispatcher shape: STAGES a dict whose early-stage values map to those handler names,
TERMINAL_STAGES == ('done', 'blocked', 'dry-run-done'), UnknownStage an Exception subclass, and stage_handler(d, stage)
resolving to the bound Driver method (raising UnknownStage naming the stage for an unknown one). Behavior tests moved
out of test_item_loop.py (#1260): GpuWaitDryRun (st_gpu dry-run), TaskRetry (st_implement), StPrBehavior (st_pr),
ResearchOnlyFixPath (the research-redo journal path) and StGpuInjectedCache (injected-cache st_gpu). Shared fakes
(PLAN, fake_home, make_driver, scripted_sh, patched_driver_env, Clock, pi_stub) come from item_loop_test_fakes.py;
test_item_loop.py re-exports the moved TestCase classes so the CI command that names it still runs them. No network,
no Pi.
Run: python3 -m unittest factory/pi/test_stages.py"""
import json, os, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
import gpu as G
import stages as S
from item_loop_test_fakes import PLAN, fake_home, make_driver, scripted_sh, patched_driver_env, Clock, pi_stub

EARLY_STAGES = {"gpu": "st_gpu", "pickup": "st_pickup", "research": "st_research", "implement": "st_implement",
                "local-verify": "st_local_verify"}

class StagesMixinShape(unittest.TestCase):   # the Stages mixin carries the early stage methods and their private helpers
    def test_stages_is_a_class_with_the_early_stage_methods(self):
        self.assertTrue(hasattr(S, "Stages"))
        for name in ("st_gpu", "st_pickup", "st_research", "st_implement", "st_local_verify"):
            self.assertTrue(callable(getattr(S.Stages, name)), name)

    def test_stages_has_the_private_helpers_and_research_prompt(self):
        for name in ("_gpu_intake_check", "_gpu_wip_check", "_gpu_free_check", "_research_in_scope_refactors",
                     "_local_verify_dry_done", "research_prompt"):
            self.assertTrue(callable(getattr(S.Stages, name)), name)

class DispatcherShape(unittest.TestCase):   # STAGES / TERMINAL_STAGES / UnknownStage / stage_handler live in stages.py
    def test_stages_is_a_dict_whose_early_stages_map_to_the_handler_names(self):
        self.assertIsInstance(S.STAGES, dict)
        for stage, handler in EARLY_STAGES.items():
            self.assertEqual(S.STAGES[stage], handler)

    def test_terminal_stages(self):
        self.assertEqual(S.TERMINAL_STAGES, ("done", "blocked", "dry-run-done"))

    def test_unknown_stage_is_an_exception_subclass(self):
        self.assertTrue(issubclass(S.UnknownStage, Exception))

    def test_stage_handler_resolves_to_the_bound_driver_method(self):
        d = object.__new__(L.Driver)   # no construction; stage_handler only needs an instance to bind on
        for stage in EARLY_STAGES:
            # bound methods compare equal when wrapping the same underlying function and instance
            self.assertEqual(S.stage_handler(d, stage), getattr(d, EARLY_STAGES[stage]))

    def test_stage_handler_raises_unknown_stage_naming_the_stage(self):
        d = object.__new__(L.Driver)
        with self.assertRaises(S.UnknownStage) as ctx:
            S.stage_handler(d, "no-such-stage")
        self.assertIn("no-such-stage", str(ctx.exception))

    def test_item_loop_reexports_the_dispatcher(self):   # item_loop.py re-exports so L.* imports keep working
        self.assertIs(L.STAGES, S.STAGES)
        self.assertIs(L.TERMINAL_STAGES, S.TERMINAL_STAGES)
        self.assertIs(L.UnknownStage, S.UnknownStage)
        self.assertIs(L.stage_handler, S.stage_handler)


class GpuWaitDryRun(unittest.TestCase):   # pins st_gpu's dry-run short-circuit before the refactor: a dry driver never waits, it takes the recorded GPU or the LARGE_GPU default
    def test_dry_run_intake_red_takes_default_gpu(self):
        with patched_driver_env(gpu_health=lambda max_age=600: {g: ("HEALTHY", "") for g in G.GPUS}) as h:
            runs = os.path.join(h, "factory-runs"); os.makedirs(runs, exist_ok=True)
            with open(os.path.join(runs, "red.json"), "w") as f:
                f.write(json.dumps({"intake": {"what": "red", "at": "2026-01-01T00:00:00+00:00"}}))
            d = make_driver(issue=28, dry_run=True)
            d.s["plan"] = dict(PLAN, size="large")
            d.st_gpu()
            self.assertEqual(d.s["stage"], "pickup")
            self.assertEqual(d.s["gpu"], G.LARGE_GPU)
            self.assertTrue(d.s.get("size"))

    def test_dry_run_wip_full_takes_recorded_gpu(self):
        with patched_driver_env(time=Clock(),
                                gpu_health=lambda max_age=600: {g: ("UNREACHABLE", "down") for g in G.GPUS}) as h:
            runs = os.path.join(h, "factory-runs"); os.makedirs(runs, exist_ok=True)
            for g in G.GPUS:
                s = os.path.join(runs, f"cmdemo1-workorders-{g}"); os.makedirs(s)
                with open(os.path.join(s, "state.json"), "w") as f:
                    f.write(json.dumps({"gpu": g, "stage": "implement", "pid": 99}))
            d = make_driver(issue=29, dry_run=True)
            d.s["plan"] = dict(PLAN); d.s["gpu"] = "ts3"
            d.st_gpu()
            self.assertEqual(d.s["gpu"], "ts3")

class TaskRetry(unittest.TestCase):   # bug (b): a failed Pi task must not be marked done: retry it under distinct names, then a Blocker
    def test_failed_pi_task_not_done_retried_then_blocked(self):
        with fake_home() as h:
            d = make_driver(issue=25)
            d.s["plan"] = dict(PLAN, tasks=[{"name": "t1", "prompt": "p"}])
            d.s["stage"] = "implement"
            d.s["wt"] = tempfile.mkdtemp(dir=h)
            calls = []
            d.pi = pi_stub(False, calls)
            d.st_implement()
            self.assertEqual(d.s.get("tasks_done", []), [])   # a failed task is never recorded done
            self.assertEqual(len(calls), L.LIMITS["local_fix"] + 1)   # retried up to the limit
            self.assertEqual(d.s["stage"], "blocked")
            self.assertNotEqual(d.s["stage"], "local-verify")
            self.assertIn("t1", d.s["blocker"])
            self.assertEqual(calls[0], "t1")
            self.assertTrue(all(n != "t1" for n in calls[1:]) and any("retry" in n.lower() for n in calls[1:]),
                            "retries run under distinct retry names")

    def test_passing_pi_task_done_and_advances(self):
        with fake_home() as h:
            d = make_driver(issue=26)
            d.s["plan"] = dict(PLAN, tasks=[{"name": "t1", "prompt": "p"}])
            d.s["stage"] = "implement"
            d.s["wt"] = tempfile.mkdtemp(dir=h)
            d.pi = pi_stub(True)
            d.st_implement()
            self.assertEqual(d.s["tasks_done"], ["t1"])   # a passing task lands in tasks_done
            self.assertEqual(d.s["stage"], "local-verify")   # and the stage advances as before

    def test_pi_task_retried_until_pass(self):
        with fake_home() as h:
            d = make_driver(issue=27)
            d.s["plan"] = dict(PLAN, tasks=[{"name": "t1", "prompt": "p"}])
            d.s["stage"] = "implement"
            d.s["wt"] = tempfile.mkdtemp(dir=h)
            calls = []
            d.pi = pi_stub(lambda cs: len(cs) > 1, calls)   # fails exactly once
            d.st_implement()
            self.assertEqual(d.s["tasks_done"], ["t1"])
            self.assertEqual(d.s["stage"], "local-verify")
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[1], "t1")
            self.assertIn("retry", calls[1].lower())

class StPrBehavior(unittest.TestCase):   # the st_pr PR-open stage behavior (st_local_verify chains into it)
    def test_st_pr_survives_non_numeric_pr_list_and_creates(self):
        with fake_home() as h:
            d = make_driver(issue=30)
            d.s["plan"] = PLAN
            d.s["wt"] = tempfile.mkdtemp(dir=h)
            d.s["default"] = "main"
            d.s["gpu"] = "obs"
            d.s["run_id"] = "run30"
            d.sh = scripted_sh({
                "list": "no open PR for that head",   # gh pr list printed a non-numeric, non-rate-limit message
                "create": "https://github.com/x/cmdemo1-workorders/pull/42",
                "graphql": "{\"data\": null}",
                "rev-parse": "abc123def",
            })
            calls = d.sh.calls
            d.usage = lambda final=False: "usage"
            d.st_pr()                       # no ValueError from the non-numeric list output
            self.assertEqual(d.s["pr"], 42)  # it went on to creating the PR
            self.assertEqual(d.s["stage"], "ci")
        self.assertTrue(any("list" in c for c in calls))
        self.assertTrue(any("create" in c for c in calls))

    def build_merge_base_repo(self, tmp):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        def git(*a, cwd):
            r = subprocess.run(["git", *a], cwd=cwd, env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertEqual(r.returncode, 0, f"git {' '.join(a)} failed: {r.stdout.strip()}")
        origin, work, wt = os.path.join(tmp, "origin.git"), os.path.join(tmp, "work"), os.path.join(tmp, "wt")
        git("init", "--bare", origin, cwd=tmp)
        git("init", "-b", "main", work, cwd=tmp)
        git("remote", "add", "origin", origin, cwd=work)
        def write(rel, text):
            p = os.path.join(work, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "w").write(text)
        write("environments/prod/versions.json", '{"v": 1}\n')
        write("factory/pi/sample.txt", "one\n")
        git("add", "-A", cwd=work)
        git("commit", "-m", "main A", cwd=work)
        a = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, env=env, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True).stdout.strip()
        git("push", "origin", "main", cwd=work)
        # main advances past the fork point with a commit touching the protected production file
        write("environments/prod/versions.json", '{"v": 2}\n')
        git("add", "environments/prod/versions.json", cwd=work)
        git("commit", "-m", "main B (prod bump)", cwd=work)
        git("push", "origin", "main", cwd=work)
        # the worktree branches from the older main commit A
        git("worktree", "add", wt, "-b", "branch", a, cwd=work)
        def sh(cmd, cwd=None, check=True):
            r = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if check and r.returncode:
                raise RuntimeError(f"failed ({r.returncode}): {cmd}\n{r.stdout}")
            return r
        return sh, wt

    def stage(self, wt, rel, text):
        open(os.path.join(wt, rel), "a").write(text)
        subprocess.run(["git", "add", rel], cwd=wt, check=True)

    def test_staged_files_merge_base_protected_empty_for_factory_pi_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            sh, wt = self.build_merge_base_repo(tmp)
            self.stage(wt, "factory/pi/sample.txt", "two\n")
            staged = L.staged_files(sh, wt, "main")
            self.assertEqual(sorted(staged), ["factory/pi/sample.txt"])   # only what the worktree staged; not main's prod bump
            self.assertEqual(L.protected_files(staged), [])

    def test_staged_files_merge_base_protected_nonempty_for_prod_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            sh, wt = self.build_merge_base_repo(tmp)
            self.stage(wt, "factory/pi/sample.txt", "two\n")
            self.stage(wt, "environments/prod/versions.json", '{"v": 3}\n')
            staged = L.staged_files(sh, wt, "main")
            self.assertIn("environments/prod/versions.json", staged)
            self.assertNotEqual(L.protected_files(staged), [])

    def st_pr_driver(self, h, issue, base_reply, staged="src/A.cs\n"):
        """Dry-run enhancement Driver whose sh is the shared scripted fixture: `base_reply` is git merge-base's
        (returncode, stdout), `staged` the paths its index holds relative to that base."""
        d = make_driver(issue=issue)
        d.s["plan"] = dict(PLAN, kind="enhancement")
        d.s["wt"] = tempfile.mkdtemp(dir=h)
        d.s["default"] = "main"; d.s["gpu"] = "obs"; d.s["run_id"] = f"run{issue}"
        d.sh = scripted_sh({"merge-base": base_reply, "--name-only": staged,
                            "create": "https://github.com/x/cmdemo1-workorders/pull/43"})
        d.usage = lambda final=False: "usage"
        return d

    def name_only_diffs(self, d):
        return [c for c in d.sh.calls if c[:3] == ["git", "diff", "--cached"] and "--name-only" in c]

    def test_st_pr_protected_file_gate_diffs_against_the_merge_base(self):
        """The enhancement gate compares the index with merge-base(HEAD, origin/<default>), not main's tip."""
        with fake_home() as h:
            d = self.st_pr_driver(h, 31, (0, "0f5e8d2c1a4b6973\n"))
            d.st_pr()
            diffs = self.name_only_diffs(d)
            self.assertEqual([c[-1] for c in diffs], ["0f5e8d2c1a4b6973"])   # the merge base, never origin/main
            self.assertNotIn("origin/main", diffs[0])
            self.assertLess(d.sh.calls.index(["git", "add", "-A"]), d.sh.calls.index(diffs[0]))   # the add still comes first
            self.assertEqual(d.s["stage"], "ci")                                # clean files: on to the PR

            d2 = self.st_pr_driver(h, 32, (0, "0f5e8d2c1a4b6973\n"), staged="infra/main.bicep\n")
            d2.st_pr()
            self.assertEqual(d2.s["stage"], "blocked")                           # the gate still bites
            self.assertIn("credentials, secrets or production setup", d2.s["blocker"])
            self.assertEqual([c[-1] for c in self.name_only_diffs(d2)], ["0f5e8d2c1a4b6973"])

            # an unresolvable merge base falls back to origin/<default>: the gate never widens
            self.assertEqual(self.st_pr_driver(h, 33, (128, "")).merge_base(), "origin/main")
            self.assertEqual(self.st_pr_driver(h, 34, (0, "   \n")).merge_base(), "origin/main")

class ResearchOnlyFixPath(unittest.TestCase):   # the research-redo fix path leaves journal activity (no commit on this path)
    def test_research_only_fix_path_leaves_journal_activity(self):   # no commit on this path: check 2 must see activity
        import inspect
        # The research-redo path lives in the verdict-FAIL helper (cmdemo1-system#918): sync_pr_research() and the
        # journal comment must stay adjacent, no commit on this path.
        src = inspect.getsource(L.Driver._st_review_verdict_fail)
        i = src.index("self.sync_pr_research()")
        self.assertIn('self.comment("Research re-done after the review FAIL', src[i:i + 300])

class StGpuInjectedCache(unittest.TestCase):   # the injected-cache st_gpu runs with no network (moved from GpuHealthCacheDi)
    def test_injected_cache_fakes_st_gpu_with_no_network(self):
        seen = []
        def health():
            seen.append(1)
            return {g: ("HEALTHY", "") for g in G.GPUS}
        cache = L.GpuHealthCache(now=lambda: 1e9, health=health)
        with patched_driver_env(time=Clock()) as h:
            d = make_driver(issue=104, health=cache)
            self.assertIs(d.gpu_health, cache)
            d.s["plan"] = dict(PLAN); d.save()
            d.comment = lambda *a, **k: None; d.wake_bot = lambda reason: None
            d.st_gpu()
        self.assertEqual(d.s["stage"], "pickup")
        self.assertEqual(d.s["gpu"], G.pick_gpu(G.classify_size(PLAN), list(G.GPUS), set()))
        self.assertEqual(seen, [1], "probed exactly once, through the injected cache")

    def test_default_driver_uses_the_shared_cache_without_network(self):
        fake = {g: ("HEALTHY", "") for g in G.GPUS}
        def no_probe(**kw):
            raise AssertionError("no network: the shared cache is fresh, nothing may probe")
        old = (L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h)
        L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h = (lambda: 1e9, no_probe, 1e9, fake)
        try:
            with patched_driver_env(time=Clock()) as h:
                d = L.Driver("cmdemo1-workorders", 103)   # dry_run=False, default health = the shared module probe
                d.s["plan"] = dict(PLAN); d.s["stage"] = "gpu"; d.save()
                d.comment = lambda *a, **k: None; d.wake_bot = lambda reason: None
                d.st_gpu()
        finally:
            L._HEALTH.now, L._HEALTH.health, L._HEALTH.at, L._HEALTH.h = old
        self.assertEqual(d.s["stage"], "pickup")
        self.assertEqual(d.s["gpu"], G.pick_gpu(G.classify_size(PLAN), list(G.GPUS), set()))

class FollowupsFileShape(unittest.TestCase):   # cmdemo1-system#1343: string entries in refactoring-followups.json never crash research
    MIXED = {"in_scope": ["rename x", {"name": "Extract helper", "prompt": "extract it"}],
             "followups": ["a plain string", {"title": "Split module", "body": "why"}]}

    def write(self, tmp, data):
        p = os.path.join(tmp, L.FOLLOWUPS_FILE)
        with open(p, "w") as f: f.write(data if isinstance(data, str) else json.dumps(data))
        return p

    def test_string_entries_are_dropped_and_object_entries_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            kept, dropped = L.load_followups(self.write(tmp, self.MIXED))
        self.assertEqual(kept, {"in_scope": [{"name": "Extract helper", "prompt": "extract it"}],
                                "followups": [{"title": "Split module", "body": "why"}]})
        self.assertEqual(dropped, 2)

    def test_non_object_missing_or_broken_file_gives_empty_lists(self):
        empty = {"in_scope": [], "followups": []}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(L.load_followups(self.write(tmp, ["just", "strings"])), (empty, 0))
            self.assertEqual(L.load_followups(self.write(tmp, {"in_scope": "not a list"})), (empty, 0))
            self.assertEqual(L.load_followups(self.write(tmp, "{not json")), (empty, 0))
            self.assertEqual(L.load_followups(os.path.join(tmp, "missing.json")), (empty, 0))

    def test_st_research_with_string_entries_files_and_runs_only_the_objects(self):
        from unittest import mock
        with patched_driver_env(time=Clock()) as h, tempfile.TemporaryDirectory() as tmp:
            d = make_driver(issue=1343)
            d.s["plan"] = dict(PLAN); d.save()
            fu = self.write(tmp, self.MIXED)
            filed, ran, logs = [], [], []
            d.research_prompt = lambda: (os.path.join(tmp, "research.md"), fu, "prompt")
            d.research_text = lambda: "## Refactoring research\n- ok"
            d.comment = lambda *a, **k: None
            d.file_followups = lambda items: filed.append(items)
            d.pi = lambda name, prompt, *a, **k: ran.append(name)
            d.local_green = lambda why: True
            d.log = logs.append
            with mock.patch.object(L, "research_ok", lambda text, files: True):
                d.st_research()
        self.assertEqual(filed, [[{"title": "Split module", "body": "why"}]])
        self.assertEqual(ran, [L.task_slug("Extract helper")[:60]])
        self.assertEqual(d.s["stage"], "implement")
        self.assertIn("refactoring-followups.json: dropped 2 non-object entries", logs)
