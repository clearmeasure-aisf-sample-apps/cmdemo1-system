"""Tests for RunStore (store.py, not yet written): the one owner of an item's state.json.

RunStore(run_dir, repo=..., issue=..., top_session=None) owns one item's state.json: `.state_p` is
<run_dir>/state.json, `.s` is the live state dict (loaded when the file exists, seeded with the defaults
repo/issue/fresh_counts when it does not), `.save(**kw)` writes keys into the state and persists it, and
`.progress()` stamps the progress time. These tests pin the load behaviors the store must have: a missing
state.json loads a default-seeded state, an existing state.json preserves its keys and values, and a
top_session argument lands in s['top_session']. No network, no Driver."""
import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
import store as S


class LoadDefaultsTests(unittest.TestCase):
    """The load side of RunStore: what .s is when the state.json is missing or already on disk, and where
    the top_session argument lands."""

    def test_missing_state_json_yields_default_seeded_state(self):
        """With no state.json on disk, RunStore still owns a state dict: repo and issue set to the
        arguments and counts seeded to item_loop.fresh_counts(); .state_p is <run_dir>/state.json."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1)
            self.assertEqual(st.state_p, os.path.join(td, "state.json"))
            self.assertEqual(st.s["repo"], "cmdemo1-workorders")
            self.assertEqual(st.s["issue"], 1)
            self.assertEqual(st.s["counts"], L.fresh_counts())

    def test_existing_state_json_preserves_keys_and_values(self):
        """A state.json already on disk loads untouched: every key and value it holds is preserved in .s."""
        with tempfile.TemporaryDirectory() as td:
            state = {"repo": "cmdemo1-workorders", "issue": 1, "stage": "ci",
                    "counts": {"local_fix": 2, "ci_fix": 0}, "note": "kept as-is"}
            with open(os.path.join(td, "state.json"), "w") as f:
                json.dump(state, f)
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1)
            self.assertEqual(st.s, state)

    def test_top_session_argument_writes_into_state(self):
        """The top_session argument is written into s['top_session']."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1, top_session="sess-42")
            self.assertEqual(st.s["top_session"], "sess-42")


class AtomicSaveTests(unittest.TestCase):
    """The save side of RunStore: a successful save leaves valid JSON with updated/pid and no <state_p>.tmp
    behind, and a failed write leaves no <state_p>.tmp behind and the previous state.json content is
    untouched."""

    def test_successful_save_leaves_valid_json_with_updated_and_pid_and_no_tmp(self):
        """After a successful save(), state.json parses as JSON with 'updated' and 'pid' keys set, and no
        '<state_p>.tmp' file remains."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1)
            st.save(stage="implement")
            self.assertFalse(os.path.exists(st.state_p + ".tmp"))
            with open(st.state_p) as f:
                on_disk = json.load(f)
            self.assertIn("updated", on_disk)
            self.assertIn("pid", on_disk)
            self.assertEqual(on_disk["pid"], os.getpid())
            self.assertEqual(on_disk["stage"], "implement")

    def test_progress_stamps_progress_at(self):
        """progress() stamps s['progress_at'] (and persists it)."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1)
            st.progress()
            self.assertIn("progress_at", st.s)
            self.assertIsInstance(st.s["progress_at"], str)
            self.assertNotEqual(st.s["progress_at"], "")
            with open(st.state_p) as f:
                self.assertIn("progress_at", json.load(f))

    def test_failed_save_leaves_no_tmp_and_previous_state_untouched(self):
        """Patching store's writer to raise: save() propagates the error, no '<state_p>.tmp' remains, and the
        previous state.json content is byte-for-byte the same."""
        with tempfile.TemporaryDirectory() as td:
            st = S.RunStore(td, repo="cmdemo1-workorders", issue=1)
            st.save(stage="implement")
            with open(st.state_p) as f:
                before = f.read()
            def boom(path, obj):
                raise RuntimeError("disk full")
            with mock.patch.object(S, "write_json", boom):
                with self.assertRaises(RuntimeError):
                    st.save(stage="ci")
            self.assertFalse(os.path.exists(st.state_p + ".tmp"))
            with open(st.state_p) as f:
                self.assertEqual(f.read(), before)


if __name__ == "__main__":
    unittest.main()
