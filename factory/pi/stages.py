"""The early stages (gpu, pickup, research, implement, local-verify) of the item driver, as a mixin
(Stages) that Driver mixes in (item_loop.py). The STAGES / TERMINAL_STAGES / UnknownStage / stage_handler
dispatcher lives here so it is the one place that names the stage-to-method map.

Imported by item_loop.py; item_loop.py re-exports STAGES, TERMINAL_STAGES, UnknownStage, stage_handler
so existing test imports (L.STAGES, L.stage_handler, ...) keep working.

No module-top import of item_loop: item_loop imports Stages to define Driver, so any item_loop helper the
moved methods need (red_load, intake_open, repo_wip, wip_limit, pid_alive, gpu_for_item, busy_gpus,
all_states, _runs_dir, pickup_comment, research_ok, task_slug, append_text, RESEARCH_FILE, FOLLOWUPS_FILE,
RESEARCH_HEAD, LIMITS, time, ...) is looked up through a function-local `import item_loop as L` at call
time, so that tests that patch item_loop module attributes (patched_driver_env patches L.time, L.gpu_health,
L.gpu_for_item, L.research_ok) still take effect.
"""
import os, sys, json, fcntl

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import gpu as G


class UnknownStage(Exception):
    """The state file names a stage with no handler: the driver records it and wakes the bot (cmdemo1-system#829)."""

STAGES = {"gpu": "st_gpu", "pickup": "st_pickup", "research": "st_research", "implement": "st_implement",
          "local-verify": "st_local_verify", "pr": "st_pr", "ci": "st_ci", "review": "st_review",
          "merge": "st_merge", "main": "st_main", "deploy": "st_deploy"}
TERMINAL_STAGES = ("done", "blocked", "dry-run-done")

def stage_handler(driver, stage):
    """The driver's bound method for a stage name. Resolved on the instance every call, so tests (and a driver that
    swaps a stage out at runtime) can patch d.st_review; never capture the bound methods at import time."""
    if stage not in STAGES:
        raise UnknownStage(f"unknown stage {stage!r}; known stages: " + ", ".join(sorted(STAGES)))
    return getattr(driver, STAGES[stage])


class Stages:
    """Mixin for Driver: the early stages (gpu, pickup, research, implement, local-verify) and their private helpers.
    No __init__: Driver owns construction. item_loop module-level names are resolved through a function-local
    `import item_loop as L` so tests that patch item_loop attributes (L.time, L.gpu_for_item, L.research_ok, ...)
    take effect."""

    def _gpu_intake_check(self, plan):
        """Intake-red check (Specification): None when intake is open, else the exact `why` string the wait loop logs."""
        import item_loop as L
        red = L.red_load()
        if L.intake_open(red, plan): return None
        return "intake stopped while red: " + "; ".join(f"{k}: {v['what']}" for k, v in red.items())

    def _gpu_wip_check(self, states, me):
        """WIP-full check (Specification, cmdemo1-system#1295): None when the repo has WIP room, else the exact `why`
        string. Counts In Progress + Review (claim_wip): the board's cards plus this box's live and pickup drivers,
        so a held card, an off-box card or a racing pickup can no longer push the repo over wip_limit. The board is
        read only when the box's own count leaves room."""
        import item_loop as L
        local = L.claim_wip(states, self.repo, self.issue, me, L.pid_alive)
        if L.wip_refusal(self.repo, local): return L.wip_refusal(self.repo, local)
        return L.wip_refusal(self.repo, L.claim_wip(states, self.repo, self.issue, me, L.pid_alive, board=self.board_wip()))

    def _gpu_free_check(self, size, up, states, me):
        """No-free-GPU check (Specification): (gpu, None) when a GPU of the right size is free, else (None, why).
        `gpu_for_item` returns `(gpu, wait_why)`; we forward its `why` when it says wait."""
        import item_loop as L
        g, why = L.gpu_for_item(self.s.get("gpu"), size, up, L.busy_gpus(states, me, L.pid_alive))
        return (g, None) if g else (None, why)

    def st_gpu(self):
        """Wait (no Grok turn, no comment; the item stays in Todo) until intake is open, the repo has WIP room on this
        box and a GPU of the right size is free; then take it. One active item per GPU slot (pro5000 has 2), so up to 5 items at once."""
        import item_loop as L
        p = self.s["plan"]; size = G.classify_size(p); t_end = L.time.time() + self.budgets.gpu_wait_h * 3600; me = os.path.basename(self.run_dir)
        while L.time.time() < t_end:
            why = self._gpu_intake_check(p)
            if why is None:
                with open(os.path.join(L._runs_dir(), "gpu.lock"), "w") as lk:
                    fcntl.flock(lk, fcntl.LOCK_EX); states = L.all_states()
                    up = G.available(self.gpu_health())
                    why = self._gpu_wip_check(states, me)
                    if why is None:
                        g, free_why = self._gpu_free_check(size, up, states, me)
                        if g:
                            self.save(gpu=g, size=size, stage="pickup"); self.log(f"GPU {g} ({self.gpu_label(g)}) for a {size} item")
                            return
                        why = free_why
            if self.dry:
                return self._gpu_dry_take(p, size, why)
            if self.s.get("wait_why") != why: self.save(wait_why=why); self.log(f"waiting: {why}")
            L.time.sleep(self.budgets.gpu_wait_s)
        self.blocker(f"waited {self.budgets.gpu_wait_h} hours to start ({self.s.get('wait_why')}).")

    def st_pickup(self):
        import item_loop as L
        p = self.s["plan"]; self.setup_worktree()
        if not self.s.get("pickup_posted"):
            self.move("In Progress"); self.comment(L.pickup_comment(p, self.s["run_id"], self.run_dir) +
                                                   f"\n- `GPU:` {self.gpu()} ({self.gpu_label()}), {self.s.get('size', 'large')} item.")
            self.save(pickup_posted=True)
        self.save(stage="research")

    def research_prompt(self):
        import item_loop as L
        p = self.s["plan"]; out = os.path.join(self.run_dir, L.RESEARCH_FILE); fu = os.path.join(self.run_dir, L.FOLLOWUPS_FILE)
        return out, fu, (
            f"Refactoring research for {self.repo}#{self.issue} ({p['pr_title']}). Change NO files in this repository: this is "
            "research before any code is written.\n\nRead the files this item will touch and their close collaborators "
            "(callers, callees, tests, sibling classes):\n" + "\n".join(f"- {f}" for f in p["files"]) + "\n\n"
            "Look for: duplication, long methods, primitive obsession, missing abstractions, and places where a known pattern "
            "(strategy, specification, builder / ObjectMother, query / command objects, value objects, etc.) would make the "
            "code clearer and easier to maintain. Give each bullet's file **path** in backticks (e.g. `src/A.cs`).\n\n"
            f"Write the findings as Markdown to {out}, starting with the line `{L.RESEARCH_HEAD}`, then one bullet per finding: "
            "file and member, the smell, the proposed refactoring or pattern, and the verdict `in scope` (small, safe, inside "
            "the files above: done in this PR) or `follow-up` (larger: filed as its own issue). When a file has nothing worth "
            "refactoring, say so in a bullet naming the file and why. End with `In scope:` and `Follow-up:` summary lines. Under "
            "it use only `###` subheadings - never `## `, which the driver reads as the end of the research section and would "
            "drop your findings.\n\n"
            f"Write {fu} as JSON: {{\"in_scope\": [{{\"name\": \"refactor-<slug>\", \"prompt\": \"<one small refactoring Pi can do "
            "with tests kept green>\"}}], \"followups\": [{\"title\": \"Refactor: <what>\", \"body\": \"<the smell, the files, the "
            "proposed pattern, and acceptance criteria: behavior unchanged, tests green>\"}]}. Use empty lists when there is "
            "none. End your reply with PASS when both files are written.")

    def st_research(self):
        """Mandatory on every item (Jeffrey, 20 Nov 2026): refactoring research before any code, findings in the issue
        journal and the PR body, small in-scope refactors in this PR (tests green), larger ones filed as follow-ups."""
        import item_loop as L
        out, fu, prompt = self.research_prompt(); p = self.s["plan"]
        text = self.research_text()
        while not L.research_ok(text, p["files"]):
            if not self.bump("research"):
                return self.blocker("the refactoring research is missing or not substantive after "
                                    f"{L.LIMITS['research']} Pi passes (`{L.RESEARCH_HEAD}` with findings per touched file).")
            self.pi(f"refactoring-research-{self.s['counts']['research']}", prompt, self.budgets.research_s)
            self.git.checkout(".", check=False); self.git.clean(check=False)
            text = self.research_text()
        extra, dropped = L.load_followups(fu)   # cmdemo1-system#1343: string entries are dropped, never crash the driver
        if dropped: self.log(f"{L.FOLLOWUPS_FILE}: dropped {dropped} non-object entr{'y' if dropped == 1 else 'ies'}")
        if not self.s.get("research_posted"):
            self.comment(f"Refactoring research (journal)\n\n{text.strip()}"); self.save(research_posted=True)
        if not self.s.get("followups_filed"):
            self.file_followups(extra.get("followups") or []); self.save(followups_filed=True)
        self._research_in_scope_refactors(out, extra)
        self.save(stage="implement")

    def _research_in_scope_refactors(self, out, extra):
        """Run the in-scope refactors the research named (at most 3), each a small Pi pass that must keep every test green;
        on red, revert the worktree (reset_hard + clean) and note in the research journal that they were left to a follow-up.
        Runs once per item (gated on refactors_done)."""
        import item_loop as L
        refs = [t for t in (extra.get("in_scope") or []) if t.get("name") and t.get("prompt")][:3]
        if not refs or self.s.get("refactors_done"):
            return
        for t in refs:
            self.pi(L.task_slug(t["name"])[:60], t["prompt"] + "\n\nBehavior must not change. Keep every "
                    "test green; never skip, delete or weaken a test. If this refactoring turns out larger than a small, "
                    "safe change inside the item's files, change nothing and end with FAIL.")
        if not self.local_green("refactor"):
            self.git.reset_hard(); self.git.clean()
            L.append_text(out, "\n- In-scope refactors were reverted: verification stayed red after the fix passes; "
                               "they are left to a follow-up.\n")
            self.log("in-scope refactors reverted (red)")
        self.save(refactors_done=True)

    def st_implement(self):
        done = set(self.s.get("tasks_done", []))
        for t in self.s["plan"]["tasks"]:
            if t["name"] in done: continue
            if not self.task_passes(t): return   # the Blocker is already raised; never mark a failed task done
            done.add(t["name"]); self.save(tasks_done=sorted(done))
        self.save(stage="local-verify")

    def st_local_verify(self):
        import item_loop as L
        if not self.local_green("local"):
            return self.blocker(f"local verification `{self.s['plan']['verify_cmd']}` is still red after "
                                f"{L.LIMITS['local_fix']} Pi fix passes.")
        if self.dry:
            return self._local_verify_dry_done()
        self.save(stage="pr")

    def _local_verify_dry_done(self):
        """Dry-run end of local-verify: stage everything, log the staged stat, and stop at the dry-run-done terminal stage
        (no commit/push/PR)."""
        self.git.add_all()
        self.log("DRY-RUN: local verification green; stopping before commit/push/PR.\n"
                 + self.git.staged_stat())
        return self.save(stage="dry-run-done")
