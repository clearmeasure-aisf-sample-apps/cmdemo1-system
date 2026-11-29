#!/usr/bin/env python3
"""RunStore: the one owner of an item's state.json (run dir). Self-contained on purpose: it imports only the
stdlib (json, os, datetime) and never imports item_loop, because item_loop imports store -- a cycle is not
acceptable. The default count keys mirror item_loop.LIMITS; Driver passes item_loop.fresh_counts as the
`fresh_counts` callable so the two never diverge."""
import datetime as dt
import json
import os

# Mirror of item_loop.LIMITS keys (item_loop.LIMITS is the source of truth; Driver hands item_loop.fresh_counts
# to RunStore, so this copy is only the fallback default).
FRESH_COUNTS_KEYS = ("local_fix", "ci_fix", "review_fail", "infra_rerun", "quality_fix", "merge_gate",
                     "research", "review_infra", "pi_relaunch", "conflict_merge")

def fresh_counts():
    """The default fresh count dict: every limit key back to zero (a copy of item_loop.fresh_counts's shape)."""
    return {k: 0 for k in FRESH_COUNTS_KEYS}

def iso(t=None):
    """UTC ISO timestamp (seconds precision), matching item_loop.iso."""
    return (t or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")

def write_json(path, obj):
    """The one atomic JSON writer: dump to `<path>.tmp` (handle closed by the with block), then os.replace over
    `path`. A failure before the replace leaves the previous file untouched and no `.tmp` behind to rely on."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(obj, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        # Never leave a .tmp behind on any failure; the previous state.json is untouched by construction.
        try: os.remove(tmp)
        except OSError: pass
        raise

class RunStore:
    """One item's state.json: `.state_p` is <run_dir>/state.json, `.s` is the live state dict (loaded when the
    file exists, seeded with the defaults repo/issue/fresh_counts when it does not), `.save(**kw)` writes keys
    into the state and persists it atomically (stamping `updated` and `pid`), and `.progress()` stamps the
    progress time. No Driver, no subprocess, no network."""

    def __init__(self, run_dir, repo, issue, top_session=None, fresh_counts=fresh_counts):
        self.run_dir = run_dir
        self.fresh_counts = fresh_counts
        self.state_p = os.path.join(run_dir, "state.json")
        self.s = {}
        if os.path.exists(self.state_p):
            with open(self.state_p) as f:
                self.s = json.load(f)
        self.s.setdefault("repo", repo)
        self.s.setdefault("issue", issue)
        self.s.setdefault("counts", fresh_counts())
        if top_session is not None:
            self.s["top_session"] = top_session

    def save(self, **kw):
        """Update the state with `kw`, stamp `updated` (ISO) and `pid`, and persist atomically."""
        self.s.update(kw)
        self.s["updated"] = iso()
        self.s["pid"] = os.getpid()
        write_json(self.state_p, self.s)

    def progress(self):
        """Stamp the progress time: save(progress_at=iso())."""
        self.save(progress_at=iso())
