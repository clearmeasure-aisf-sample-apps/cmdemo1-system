#!/usr/bin/env python3
"""Tests the std-crap-gate composite's script without GitHub: runs the action's Python with fixture Cobertura files and
baselines (std-selftest, job lint). Exercises: compiler-generated ordinal numbers do not make a baselined method NEW;
a really new method over the threshold still fails; a baselined method that got worse still fails."""
import json, os, pathlib, subprocess, sys, tempfile, yaml
from xml.sax.saxutils import quoteattr

ACTION = pathlib.Path(__file__).with_name("action.yml")
script = yaml.safe_load(ACTION.read_text())["runs"]["steps"][0]["run"]

def cobertura(methods):
    rows = "".join(
        f'<class name={quoteattr(c)}><methods><method name={quoteattr(n)} signature="()" complexity="{cx}" line-rate="{lr}"/></methods></class>'
        for c, n, cx, lr in methods)
    return f'<?xml version="1.0"?><coverage><packages><package><classes>{rows}</classes></package></packages></coverage>'

def run(methods, allowed):
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "TestResults" / "a").mkdir(parents=True)
        (p / "TestResults" / "a" / "coverage.cobertura.xml").write_text(cobertura(methods))
        (p / "crap-baseline.json").write_text(json.dumps({"threshold": 30, "allowed": allowed}))
        env = dict(os.environ, RESULTS="TestResults", BASELINE="crap-baseline.json", MAX_THRESHOLD="30", BASE_REF="")
        env.pop("GITHUB_STEP_SUMMARY", None)
        r = subprocess.run([sys.executable, "-c", script], cwd=d, env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

failures = 0
def case(name, got, want):
    global failures
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": expected exit {want}, got {got}"))
    failures += 0 if ok else 1

svc = "Twin.GitHubSyncService/<SyncAsync>d__18"
case("a renumbered async state machine matches its baselined score",
     run([(svc, "MoveNext", 10, 0)], {"Twin.GitHubSyncService/<SyncAsync>d__17::MoveNext()": 110.0})[0], 0)
case("a renumbered closure matches its baselined score",
     run([("Twin.A/<>c__DisplayClass14_0", "<Run>b__2", 10, 0)], {"Twin.A/<>c__DisplayClass12_0::<Run>b__0()": 110.0})[0], 0)
case("a new method over the threshold still fails",
     run([(svc, "MoveNext", 10, 0), ("Twin.B", "Other", 10, 0)], {"Twin.GitHubSyncService/<SyncAsync>d__17::MoveNext()": 110.0})[0], 1)
case("a baselined method that got worse still fails",
     run([(svc, "MoveNext", 12, 0)], {"Twin.GitHubSyncService/<SyncAsync>d__17::MoveNext()": 110.0})[0], 1)
case("a method under the threshold passes without a baseline entry", run([("Twin.C", "Small", 2, 1)], {})[0], 0)
sys.exit(1 if failures else 0)
