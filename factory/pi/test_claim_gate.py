"""Unit tests of the claim gate (cmdemo1-system#1295): a repo's In Progress + Review count -- board cards, held and
off-box items included, plus this box's live and pickup drivers -- is checked against wip_limit before an item claims a
slot. No network, no Pi. Run: python3 -m unittest factory/pi/test_claim_gate.py"""
import json, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
from item_loop_test_fakes import PLAN, fake_home, make_driver

REAL_BOARD_WIP = L.board_wip_issues   # captured at import: fake_home stubs L.board_wip_issues inside its block
SYS = "cmdemo1-system"
ALIVE = lambda pid: True

def page(rows, more=False, cursor=None, project=None):
    """One BOARD_WIP_QUERY reply: rows are (issue number, Status name or None)."""
    nodes = [{"number": n, "projectItems": {"nodes": ([{"project": {"id": project or L.PROJECT},
                                                         "fieldValueByName": ({"name": c} if c else None)}])}} for n, c in rows]
    return json.dumps({"data": {"repository": {"issues": {"pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}}}})

class FakeGh:
    """gh(*args) double answering from an ordered list of (returncode, stdout); records each call's args."""
    def __init__(self, replies): self.replies, self.calls = list(replies), []
    def __call__(self, *a):
        self.calls.append(list(a)); rc, out = self.replies[min(len(self.calls), len(self.replies)) - 1]
        return L.subprocess.CompletedProcess(a, rc, out, "")

class BoardRead(unittest.TestCase):
    def test_page_keeps_only_in_progress_and_review_on_this_board(self):
        out = page([(1, "In Progress"), (2, "Review"), (3, "Todo"), (4, None), (5, "Merged")])
        self.assertEqual(L.board_wip_page(out), ({1, 2}, False, None))
        self.assertEqual(L.board_wip_page(page([(9, "Review")], project="PVT_other")), (set(), False, None))

    def test_unparseable_page_is_none(self):
        for bad in ("", "not json", '{"errors": [{"message": "rate limited"}]}', None):
            self.assertIsNone(L.board_wip_page(bad))

    def test_paginates_with_explicit_cursor_and_unions(self):
        gh = FakeGh([(0, page([(1, "Review")], more=True, cursor="c1")), (0, page([(7, "In Progress")]))])
        self.assertEqual(REAL_BOARD_WIP(SYS, gh), {1, 7})
        self.assertNotIn("c=c1", gh.calls[0]); self.assertIn("c=c1", gh.calls[1])

    def test_failure_or_runaway_pagination_is_none_and_ends(self):
        self.assertIsNone(REAL_BOARD_WIP(SYS, FakeGh([(1, "")])))                               # gh error
        self.assertIsNone(REAL_BOARD_WIP(SYS, FakeGh([(0, page([], more=True, cursor="same"))])))   # repeated cursor
        gh = FakeGh([(0, page([], more=True, cursor=f"c{i}")) for i in range(L.BOARD_WIP_MAX_PAGES + 5)])
        self.assertIsNone(REAL_BOARD_WIP(SYS, gh)); self.assertEqual(len(gh.calls), L.BOARD_WIP_MAX_PAGES)
        def boom(*a): raise L.subprocess.TimeoutExpired("gh", 1)
        self.assertIsNone(REAL_BOARD_WIP(SYS, boom))

class ClaimWip(unittest.TestCase):
    def test_nov29_held_review_card_counts(self):
        """The Nov 29 3:24 PM CT case: #1122 held (HOLD file) with its card in Review, #1133 in review, #1260 in
        research. The box-only count saw 2; the claim gate sees 3 and refuses #1139."""
        with fake_home() as h:
            os.makedirs(os.path.join(h, "factory-runs", f"{SYS}-1122"))
            with open(os.path.join(h, "factory-runs", f"{SYS}-1122", "HOLD"), "w") as f: f.write("handed-off: box Claude review")
            states = [(f"{SYS}-1122", {"repo": SYS, "issue": 1122, "stage": "blocked", "resume_stage": "review", "pid": 1}),
                      (f"{SYS}-1133", {"repo": SYS, "issue": 1133, "stage": "review", "pid": 2}),
                      (f"{SYS}-1260", {"repo": SYS, "issue": 1260, "stage": "research", "pid": 3}),
                      (f"{SYS}-1139", {"repo": SYS, "issue": 1139, "stage": "gpu", "pid": 4})]
            self.assertEqual(L.repo_wip(states, SYS, f"{SYS}-1139", ALIVE), 2)   # the old gate: room, so #1139 claimed
            got = L.claim_wip(states, SYS, 1139, f"{SYS}-1139", ALIVE, board={1122, 1133, 1260})
            self.assertEqual(got, {1122, 1133, 1260})
            self.assertIn("WIP is full for cmdemo1-system (3)", L.wip_refusal(SYS, got))
            self.assertIn("#1122, #1133, #1260", L.wip_refusal(SYS, got))

    def test_live_pickup_counts_but_dead_pickup_does_not(self):
        states = [("a", {"repo": SYS, "issue": 5, "stage": "pickup", "pid": 1})]
        self.assertEqual(L.claim_wip(states, SYS, 9, None, ALIVE), {5})
        self.assertEqual(L.claim_wip(states, SYS, 9, None, lambda pid: False), set())

    def test_off_box_card_counts_and_union_dedups(self):
        states = [("a", {"repo": SYS, "issue": 5, "stage": "ci", "pid": 1})]
        self.assertEqual(L.claim_wip(states, SYS, 9, None, ALIVE, board={5, 77}), {5, 77})

    def test_self_and_other_repos_excluded(self):
        states = [("me", {"repo": SYS, "issue": 9, "stage": "pickup", "pid": 1}),
                  ("w", {"repo": "cmdemo1-workorders", "issue": 5, "stage": "ci", "pid": 1})]
        self.assertEqual(L.claim_wip(states, SYS, 9, "me", ALIVE, board={9, 3}), {3})

    def test_cap_per_repo(self):
        self.assertIsNone(L.wip_refusal(SYS, {1, 2}))
        self.assertIsNotNone(L.wip_refusal(SYS, {1, 2, 3}))
        self.assertIsNone(L.wip_refusal("cmdemo1-dashboard", set(range(7))))
        self.assertIsNotNone(L.wip_refusal("cmdemo1-dashboard", set(range(8))))

class DriverGate(unittest.TestCase):
    def test_gpu_wip_check_refuses_on_board_count(self):
        with fake_home():
            L.board_wip_issues = lambda repo, gh: {1122, 1133, 1260}
            d = make_driver(issue=1139, repo=SYS)
            why = d._gpu_wip_check([], os.path.basename(d.run_dir))
            self.assertIn("WIP is full for cmdemo1-system (3)", why)
            L.board_wip_issues = lambda repo, gh: {1122, 1133}
            self.assertIsNone(d._gpu_wip_check([], os.path.basename(d.run_dir)))

    def test_board_read_failure_falls_back_to_box_states_and_logs(self):
        with fake_home():
            d = make_driver(issue=1139, repo=SYS)
            self.assertIsNone(d._gpu_wip_check([], os.path.basename(d.run_dir)))   # board None, box empty: room
            with open(os.path.join(d.run_dir, "driver.log")) as f: self.assertIn("board WIP read failed", f.read())
            self.assertTrue(d.s.get("board_wip_failed"))

    def test_board_not_read_when_box_alone_is_full(self):
        with fake_home():
            calls = []
            L.board_wip_issues = lambda repo, gh: calls.append(repo) or set()
            d = make_driver(issue=9, repo=SYS)
            states = [(f"x{i}", {"repo": SYS, "issue": i, "stage": "ci", "pid": os.getpid()}) for i in (1, 2, 3)]
            self.assertIsNotNone(d._gpu_wip_check(states, os.path.basename(d.run_dir)))
            self.assertEqual(calls, [])

    def test_resume_past_gpu_wait_is_gated_unless_already_counted(self):
        with fake_home():
            d = make_driver(issue=1139, repo=SYS)
            d.s.update(stage="review", column="Todo")
            L.board_wip_issues = lambda repo, gh: {1122, 1133, 1260}
            self.assertIn("WIP is full", d.resume_wip_refusal())          # card in Todo, lane full: refused
            L.board_wip_issues = lambda repo, gh: {1122, 1133, 1139}
            self.assertIsNone(d.resume_wip_refusal())                    # its own card is already counted
            L.board_wip_issues = lambda repo, gh: {1122, 1133}
            self.assertIsNone(d.resume_wip_refusal())                    # a slot is free
            d.s.update(stage="gpu"); L.board_wip_issues = lambda repo, gh: {1, 2, 3}
            self.assertIsNone(d.resume_wip_refusal())                    # st_gpu gates a gpu-stage start itself

    def test_cmd_start_refuses_and_leaves_state_untouched(self):
        with fake_home():
            d = make_driver(issue=1139, repo=SYS, dry_run=False)
            with open(os.path.join(d.run_dir, L.PLAN_FILE), "w") as f: json.dump(dict(PLAN, repo=SYS, issue=1139), f)
            d.s.update(stage="review", status="held", column="Todo"); d.save()
            L.board_wip_issues = lambda repo, gh: {1122, 1133, 1260}
            launched = []
            old_gh, old_popen = L.Driver.gh, L.subprocess.Popen
            L.Driver.gh = lambda self, *a, **k: L.subprocess.CompletedProcess(a, 0, "[]", "")
            L.subprocess.Popen = lambda *a, **k: launched.append(a)
            try:
                a = L.argparse.Namespace(repo=SYS, issue=1139, top_session=None, resume=True, dry_run=False)
                with self.assertRaises(SystemExit) as e: L.cmd_start(a)
                self.assertEqual(e.exception.code, 0)
            finally:
                L.Driver.gh, L.subprocess.Popen = old_gh, old_popen
            self.assertEqual(launched, [])
            with open(d.state_p) as f: self.assertEqual(json.load(f)["stage"], "review")

if __name__ == "__main__": unittest.main()
