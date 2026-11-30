#!/usr/bin/env python3
"""RunStore: the one owner of an item's state.json (run dir). Self-contained on purpose: it imports only the
stdlib (json, os, datetime) and never imports item_loop, because item_loop imports store -- a cycle is not
acceptable. It knows no limit keys either: `fresh_counts` is a required constructor argument (Driver passes
item_loop.fresh_counts), and that function is the one definition of an empty counts dict.

The wire format is pinned: state.json is the flat JSON dict dumped with indent=1 -- cmd_status, the watchdog and
the bot's wake read it, and its on-disk shape must not change under them."""
import datetime as dt
import json
import os

def iso(t=None):
    """UTC ISO timestamp (seconds precision), matching item_loop.iso."""
    return (t or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")

def state_path(run_dir):
    """The state.json path for a run dir."""
    return os.path.join(run_dir, "state.json")

def write_json(path, obj):
    """The one atomic JSON writer: dump `obj` in the wire format (flat dict, indent=1) to `<path>.tmp` (handle
    closed by the with block), then os.replace over `path`. A failure before the replace leaves the previous file
    untouched and no `.tmp` behind to rely on."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(json.dumps(obj, indent=1))
        os.replace(tmp, path)
    except BaseException:
        # Never leave a .tmp behind on any failure; the previous state.json is untouched by construction.
        try: os.remove(tmp)
        except OSError: pass
        raise

class RunStore:
    """One item's state.json: `.state_p` is <run_dir>/state.json, `.s` is the live state dict (loaded when the
    file exists, seeded with the defaults repo/issue/fresh_counts when it does not). The single write path is
    `.persist()` (stamps `updated` and `pid`, writes atomically); every state change goes through `.apply()`
    (in-memory only: update keys, or rebind to a resume decision's answer) or one of its convenience paths
    (.save / .set_many / .bump / .clear / .append_top_session / .progress). No Driver, no subprocess, no network."""

    def __init__(self, run_dir, repo, issue, fresh_counts, top_session=None):
        self.run_dir = run_dir
        self.fresh_counts = fresh_counts
        self.state_p = state_path(run_dir)
        self.s = {}
        if os.path.exists(self.state_p):
            with open(self.state_p) as f:
                self.s = json.load(f)
        self.s.setdefault("repo", repo)
        self.s.setdefault("issue", issue)
        self.s.setdefault("counts", fresh_counts())
        if top_session: self.s["top_session"] = top_session   # the old Driver.__init__ falsy check: "" is not a session

    @staticmethod
    def load(path):
        """The state.json at `path`: its dict, or None when the file is missing or unparseable (the all_states
        scan skips those)."""
        try:
            with open(path) as f: return json.load(f)
        except Exception: return None

    def apply(self, resume=None, **kw):
        """Apply in-memory only (no write): a resume rebinds `.s` -- to `resume.apply(self.s)` for a resume
        decision (item_loop.Resume, or any object with `apply(state)`), or to the plain state dict `resume` is
        (the answer the rule's functional entry point apply_resume already returned) -- the one place a state
        rebind happens, so a stage never re-points the store -- and `kw` updates the keys in place. Returns the
        live `.s`."""
        if resume is not None:
            self.s = resume.apply(self.s) if hasattr(resume, "apply") else resume
        if kw: self.s.update(kw)
        return self.s

    def persist(self):
        """Stamp `updated` (ISO) and `pid` on `.s` and write it atomically to `.state_p` -- the single write path."""
        self.s["updated"] = iso(); self.s["pid"] = os.getpid()
        write_json(self.state_p, self.s)

    def save(self, **kw):
        """apply(**kw) + persist(): update the keys and write them in one atomic pass."""
        self.apply(**kw); self.persist()

    def set_many(self, **kw):
        """Write many keys at once (including a replacement of the counts sub-object): apply(**kw) + persist()."""
        self.save(**kw)

    @property
    def counts(self):
        """The counts sub-object of `.s` (what an empty one is, fresh_counts says -- not this store)."""
        return self.s["counts"]

    def bump(self, key):
        """Increment `counts[key]` and persist; returns the new count (the LIMITS comparison stays with the
        caller: the store knows no limit values)."""
        c = self.counts; c[key] = c.get(key, 0) + 1
        self.persist()
        return c[key]

    def clear(self, key):
        """Remove `key` from `.s` in-memory only (no write): the caller's next save / persist carries the
        removal."""
        self.s.pop(key, None)

    def append_top_session(self, session):
        """Append `session` to `s['top_sessions']` (deduped) in-memory only (no write): the caller persists."""
        self.s.setdefault("top_sessions", [])
        if session not in self.s["top_sessions"]: self.s["top_sessions"].append(session)

    def progress(self):
        """Stamp the progress time: save(progress_at=iso())."""
        self.save(progress_at=iso())
