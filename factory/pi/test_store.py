"""Tests for RunStore (store.py): the one owner of an item's state.json.

RunStore(run_dir, repo=..., issue=..., fresh_counts=..., top_session=None) owns one item's state.json: `.state_p`
is <run_dir>/state.json, `.s` is the live state dict (loaded when the file exists, seeded with the defaults
repo/issue/fresh_counts when it does not), and the single write path is `.persist()` (`.save(**kw)` = apply +
persist), with `.progress()` stamping the progress time. These tests pin the load behaviors the store must have:
a missing state.json loads a default-seeded state, an existing state.json preserves its keys and values, a
top_session argument lands in s['top_session'] and an empty one writes nothing, and the save side is atomic: a
real mid-write failure (os.replace raising after the .tmp exists) leaves no `<state_p>.tmp` behind and the
previous state.json byte-for-byte untouched, in the pinned wire format (flat JSON dict, indent=1). make_state is
the ObjectMother for a full state.json. No network, no Driver, no item_loop import: the store is self-contained."""
import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store as S

def fresh_counts():
    """The empty counts dict these tests seed the store with (the store knows no limit keys: the caller says them)."""
    return {k: 0 for k in ("local_fix", "ci_fix", "review_fail", "infra_rerun", "quality_fix", "merge_gate",
                           "research", "review_infra", "pi_relaunch", "conflict_merge")}

def make_state(**over):
    """ObjectMother: a full state.json as the store reads and writes it (the fields a real item's state has);
    `over` overrides or adds any field. The one fixture these tests build state from."""
    s = {"repo": "cmdemo1-workorders", "issue": 1, "stage": "implement", "status": "running", "gpu": "obs",
         "pr": 5, "counts": fresh_counts(), "start": "2026-01-01T00:00:00+00:00",
         "updated": "2026-01-01T00:30:00+00:00", "pid": 1234}
    s.update(over)
    return s

def write_state(td, state):
    with open(os.path.join(td, "state.json"), "w") as f:
        json.dump(state, f)

def read_state(td):
    with open(os.path.join(td, "state.json")) as f:
        return json.load(f)

class LoadDefaultsTests(unittest.TestCase):
    """The load side of RunStore: what .s is when the state.json is missing or already on disk, and where
    the top_session argument lands."""

    def test_missing_state_json_yields_default_seeded_state(self):
        """With no state.json on disk, RunStore still owns a state dict: repo and issue set to the
        arguments and counts seeded to the fresh_counts it was given; .state_p is <run_dir>/state.json."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            self.assertEqual(st.state_p, os.path.join(td, "state.json"))
            self.assertEqual(st.s["repo"], "cmdemo1-workorders")
            self.assertEqual(st.s["issue"], 1)
            self.assertEqual(st.s["counts"], fresh_counts())

    def test_existing_state_json_preserves_keys_and_values(self):
        """A state.json already on disk loads untouched: every key and value it holds is preserved in .s."""
        with tempfile.TemporaryDirectory() as td:
            state = make_state(stage="ci", counts={"local_fix": 2, "ci_fix": 0}, note="kept as-is")
            write_state(td, state)
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            self.assertEqual(st.s, state)

    def test_top_session_argument_writes_into_state(self):
        """The top_session argument is written into s['top_session']."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts, top_session="sess-42")
            self.assertEqual(st.s["top_session"], "sess-42")

    def test_empty_top_session_argument_writes_nothing(self):
        """An empty top_session is not a session: s['top_session'] is not written (the old Driver.__init__ falsy
        check), so state.json's shape is the same as today's."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts, top_session="")
            self.assertNotIn("top_session", st.s)

class ApplyPersistTests(unittest.TestCase):
    """The apply + persist split and the counts / top_sessions helpers: an in-memory change is visible in
    state.json only after a persist(), and a resume decision rebinds the store's own .s."""

    class _Resume:   # stands in for item_loop.Resume: apply(state) -> a new dict, the caller's untouched
        def __init__(self, stage): self.stage = stage
        def apply(self, state):
            st = dict(state or {}); st["stage"] = self.stage; st.pop("blocker", None)
            return st

    def test_apply_kw_updates_in_memory_until_persist(self):
        """apply(**kw) updates .s without writing: state.json does not exist until persist() (save is the
        apply + persist pair)."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            st.apply(stage="ci")
            self.assertEqual(st.s["stage"], "ci")
            self.assertFalse(os.path.exists(st.state_p), "apply() must not write")
            st.persist()
            self.assertEqual(read_state(td)["stage"], "ci")

    def test_apply_resume_rebinds_the_store_state(self):
        """apply(resume) rebinds .s to resume.apply(.s) -- the hold_blocked rebind the store owns: the old dict
        is untouched, the store persists the new one, and apply returns the live .s for the caller to sync."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            st.apply(stage="implement", blocker="checks red")
            old = st.s
            live = st.apply(self._Resume("ci"))
            self.assertIs(live, st.s)
            self.assertIsNot(st.s, old)
            self.assertEqual(st.s["stage"], "ci")
            self.assertNotIn("blocker", st.s)
            self.assertEqual(old["stage"], "implement")
            st.persist()
            self.assertEqual(read_state(td)["stage"], "ci")

    def test_bump_clear_set_many_and_append_top_session(self):
        """bump increments counts[key] and persists (returning the new count); clear removes a key in-memory
        (the next persist carries it); set_many writes many keys at once, including a replacement counts dict;
        append_top_session dedupes into s['top_sessions']."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            self.assertEqual(st.bump("local_fix"), 1)
            self.assertEqual(read_state(td)["counts"]["local_fix"], 1)
            st.apply(gh_wait="rate limited")
            st.clear("gh_wait"); st.persist()
            self.assertNotIn("gh_wait", read_state(td))
            st.set_many(stage="review", counts={**st.counts, "review_infra": 0})
            on_disk = read_state(td)
            self.assertEqual(on_disk["stage"], "review")
            self.assertEqual(on_disk["counts"]["local_fix"], 1)
            st.append_top_session("grok-a"); st.append_top_session("grok-a"); st.persist()
            self.assertEqual(read_state(td)["top_sessions"], ["grok-a"])

class AtomicSaveTests(unittest.TestCase):
    """The save side of RunStore: a successful save leaves valid JSON in the wire format (flat dict, indent=1)
    with updated/pid and no <state_p>.tmp behind, and a failed write leaves no <state_p>.tmp behind and the
    previous state.json content is untouched."""

    def test_successful_save_leaves_valid_json_with_updated_and_pid_and_no_tmp(self):
        """After a successful save(), state.json parses as JSON with 'updated' and 'pid' keys set, is written in
        the wire format (the flat dict dumped with indent=1 -- cmd_status, the watchdog and the bot's wake read
        it), and no '<state_p>.tmp' file remains."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            st.save(stage="implement")
            self.assertFalse(os.path.exists(st.state_p + ".tmp"))
            with open(st.state_p) as f:
                raw = f.read()
            on_disk = json.loads(raw)
            self.assertIn("updated", on_disk)
            self.assertIn("pid", on_disk)
            self.assertEqual(on_disk["pid"], os.getpid())
            self.assertEqual(on_disk["stage"], "implement")
            self.assertEqual(raw, json.dumps(on_disk, indent=1), "the on-disk shape stays the flat indent=1 dict")

    def test_progress_stamps_progress_at(self):
        """progress() stamps s['progress_at'] (and persists it)."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            st.progress()
            self.assertIn("progress_at", st.s)
            self.assertIsInstance(st.s["progress_at"], str)
            self.assertNotEqual(st.s["progress_at"], "")
            self.assertIn("progress_at", read_state(td))

    def test_failed_save_leaves_no_tmp_and_previous_state_untouched(self):
        """A real mid-write failure -- os.replace raising after the .tmp has been written, so write_json's own
        cleanup branch runs: save() propagates the error, no '<state_p>.tmp' remains, and the previous
        state.json content is byte-for-byte the same."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, fresh_counts=fresh_counts)
            st.save(stage="implement")
            with open(st.state_p) as f:
                before = f.read()
            def boom(src, dst):
                raise OSError("disk full on replace")
            with mock.patch.object(S.os, "replace", boom):
                with self.assertRaises(OSError):
                    st.save(stage="ci")
            self.assertFalse(os.path.exists(st.state_p + ".tmp"))
            with open(st.state_p) as f:
                self.assertEqual(f.read(), before)


if __name__ == "__main__":
    unittest.main()
