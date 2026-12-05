#!/usr/bin/env python3
"""Tests of the Pi item driver's ensure_issue / ensure_pr helpers, moved out of test_item_loop.py (#1028) so that
file stops growing -- the same move #1021 made for the process-group kill tests and #1022 for the scrub rule tests.
Moved unchanged (every test name and assertion as it was): EnsureIssueTests (#831) and EnsurePrTests and
EnsurePrNumberParse (#922), whole classes including their driver_and_gh helpers. The gh mock both helper classes
shared is one fake (fake_gh) in item_loop_test_fakes.py instead of a copy in each class.
Mocked self.gh, no network, nothing outside a TemporaryDirectory. test_item_loop.py re-exports the TestCase
classes here so the CI command that names it still runs them.
Run: python3 -m unittest factory/pi/test_ensure.py"""
import json, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
from item_loop_test_fakes import PLAN, fake_home, make_driver, driver_with_gh

class EnsureIssueTests(unittest.TestCase):   # cmdemo1-system#831: the shared ensure_issue helper - mocked self.gh, no network
    """Every test records each d.gh call (positional args and kwargs) and asserts them exactly:
    the open-issues list, then the issue create with the correct title, label and --assignee (only when given).
    TDD: these are red until the helper lands in implement-ensure-issue-helper."""

    REPO = "cmdemo1-system"

    def driver_and_gh(self, titles, create_rc=0, create_stdout="123\n"):
        d, gh = driver_with_gh({
            ('api',): json.dumps(titles),
            ('issue', 'create'): (create_rc, create_stdout),
        }, repo=self.REPO, issue=831)
        return d, gh.calls

    def test_creates_when_title_absent_and_returns_issue_number(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh(["Some other followup"])
            self.assertEqual(d.ensure_issue("New followup", "Body text", "enhancement", assignee=L.BOT), "123")
            full = f"{L.ORG}/{self.REPO}"   # the default repo is self.repo, as a full repo name
            self.assertEqual(calls[0].args, ["api", f"repos/{full}/issues?state=open&labels=enhancement&per_page=100",
                                            "--jq", "[.[].title]"])
            self.assertEqual(calls[0].kwargs, {"check": False})
            self.assertEqual(calls[1].kwargs, {"write": True, "check": False})
            body_f = calls[1].arg_value('--body-file')
            self.assertTrue(body_f.startswith(d.run_dir + os.sep + "logs" + os.sep), body_f)
            self.assertIn(L.scrub("Body text"), open(body_f).read())
            self.assertEqual(calls[1].args, ["issue", "create", "-R", full, "--title", "New followup",
                                             "--body-file", body_f, "--label", "enhancement", "--assignee", L.BOT])
            self.assertEqual(len(calls), 2)

    def test_no_assignee_flag_when_assignee_not_given(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh(["Some other followup"])
            self.assertEqual(d.ensure_issue("New followup", "Body text", "enhancement"), "123")
            full = f"{L.ORG}/{self.REPO}"
            body_f = calls[1].arg_value('--body-file')
            self.assertEqual(calls[1].args, ["issue", "create", "-R", full, "--title", "New followup",
                                             "--body-file", body_f, "--label", "enhancement"])
            self.assertEqual(calls[1].kwargs, {"write": True, "check": False})
            self.assertNotIn("--assignee", calls[1].args)

    def test_existing_title_is_not_created(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh(["New followup"])
            self.assertIsNone(d.ensure_issue("New followup", "Body text", "enhancement"))
            self.assertEqual(len(calls), 1)   # the open-issues list only; no create call

    def test_dedup_is_case_insensitive(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh(["Existing"])
            self.assertIsNone(d.ensure_issue("existing", "Body text", "enhancement", case_insensitive=True))
            self.assertEqual(len(calls), 1)   # 'existing' matches the open 'Existing'; no create call

    def test_exact_match_when_not_case_insensitive(self):   # fix_forward_issue keeps its exact-match dedup
        with fake_home() as h:
            d, calls = self.driver_and_gh(["fix: a"])
            full = f"{L.ORG}/{self.REPO}"
            self.assertEqual(d.ensure_issue("Fix: A", "Body text", "fix-forward", assignee=L.BOT, case_insensitive=False), "123")
            self.assertEqual(len(calls), 2)   # different case is not a duplicate: it is created
            body_f = calls[1].arg_value('--body-file')
            self.assertEqual(calls[1].args, ["issue", "create", "-R", full, "--title", "Fix: A",
                                             "--body-file", body_f, "--label", "fix-forward", "--assignee", L.BOT])
            self.assertEqual(calls[1].kwargs, {"write": True, "check": False})

    def test_explicit_repo_overrides_the_default(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh([])
            self.assertEqual(d.ensure_issue("New followup", "Body text", "enhancement", repo="other"), "123")
            full = f"{L.ORG}/other"
            self.assertEqual(calls[0].cmd[1], f"repos/{full}/issues?state=open&labels=enhancement&per_page=100")
            create_args = calls[1].args
            self.assertEqual(calls[1].arg_value('-R'), full)

    def test_create_failure_returns_none(self):
        with fake_home() as h:
            d, calls = self.driver_and_gh([], create_rc=1, create_stdout="HTTP 422: Validation Failed")
            self.assertIsNone(d.ensure_issue("New followup", "Body text", "enhancement"))
            self.assertEqual(len(calls), 2)   # the list ran, the create was attempted and failed


class EnsurePrTests(unittest.TestCase):   # cmdemo1-system#922: the shared ensure_pr helper - mocked self.gh, no network
    """ensure_pr is the PR-version of the find-existing-or-create pattern (the ensure_issue pattern, for a different
    object): saved PR first, then the open PR for this branch, then create. It consolidates PR-number parsing and
    creation in one place. Every test records each d.gh call and asserts the exact gh args. create_pr must RAISE when
    gh's output does not parse to a number - it must never save pr=None and let st_ci run `gh pr checks None`."""

    REPO = "cmdemo1-workorders"

    def driver_and_gh(self, list_stdout="", create_stdout="", create_rc=0, saved_pr=None, issue=922):
        """A dry-run driver with its plan/default/gpu/run_id set and self.gh mocked: `pr list` answers `list_stdout`,
        `pr create` answers (create_rc, create_stdout). Returns (driver, call recorder)."""
        d, gh = driver_with_gh({
            ('pr', 'list'): list_stdout,
            ('pr', 'create'): (create_rc, create_stdout),
        }, repo=self.REPO, issue=issue)
        d.s["plan"] = PLAN
        d.s["default"] = "main"
        d.s["gpu"] = "obs"
        d.s["run_id"] = "run922"
        if saved_pr is not None: d.s["pr"] = saved_pr
        d.usage = lambda final=False: "usage"
        return d, gh.calls

    def test_saved_pr_shortcut_returns_without_gh_call(self):
        with fake_home():
            d, calls = self.driver_and_gh(saved_pr=77)
            self.assertEqual(d.ensure_pr("abc123def"), 77)
            self.assertEqual(calls, [])   # no gh call at all when the PR is already saved

    def test_adopts_an_already_open_pr(self):
        with fake_home():
            d, calls = self.driver_and_gh(list_stdout="55\n")
            self.assertEqual(d.ensure_pr("abc123def"), 55)
            self.assertEqual(d.s["pr"], 55)
            # exactly one gh call: the pr list; no create
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].args[0:2], ["pr", "list"])
            self.assertEqual(calls[0].arg_value('--head'), PLAN["branch"])
            self.assertEqual(calls[0].kwargs.get("check"), False)

    def test_creates_new_pr_when_none_open(self):
        with fake_home():
            url = f"https://github.com/{L.ORG}/{self.REPO}/pull/42"
            d, calls = self.driver_and_gh(list_stdout="", create_stdout=url + "\n")
            self.assertEqual(d.ensure_pr("abc123def"), 42)
            self.assertEqual(d.s["pr"], 42)
            verbs = [(c.args[0], c.args[1]) for c in calls if c.args]
            # the first two gh calls are the find-then-create; move/comment add api/graphql + issue/comment after
            self.assertEqual(verbs[0], ("pr", "list")); self.assertEqual(verbs[1], ("pr", "create"))
            create_call = next(c for c in calls if c.args and c.args[0:2] == ["pr", "create"])
            self.assertEqual(create_call.args, ["pr", "create", "-R", f"{L.ORG}/{self.REPO}",
                                                "--head", PLAN["branch"], "--base", "main", "--title", PLAN["pr_title"],
                                                "--body-file", create_call.arg_value("--body-file")])
            self.assertEqual(next(c.kwargs for c in calls if c.args and c.args[0:2] == ["pr", "create"]).get("write"), True)

    def test_create_pr_parses_number_from_url_with_trailing_slash(self):
        with fake_home():
            url = f"https://github.com/{L.ORG}/{self.REPO}/pull/88/"
            d, calls = self.driver_and_gh(create_stdout=url + "\n")
            self.assertEqual(d.create_pr("abc123def"), 88)
            self.assertEqual(d.s["pr"], 88)

    def test_create_pr_parses_number_from_plain_url(self):
        with fake_home():
            url = f"https://github.com/{L.ORG}/{self.REPO}/pull/88"
            d, calls = self.driver_and_gh(create_stdout=url + "\n")
            self.assertEqual(d.create_pr("abc123def"), 88)

    def test_create_pr_raises_on_unparseable_output(self):
        """The regression the prior attempt introduced: unparseable create output must raise, not save pr=None."""
        for bad in ("", "HTTP 422: Validation Failed", "not a number", "42abc"):
            with fake_home():
                d, calls = self.driver_and_gh(create_rc=0, create_stdout=bad + "\n")
                with self.assertRaises(RuntimeError):
                    d.create_pr("abc123def")
                self.assertNotIn("pr", d.s)   # never saved a pr (certainly not None)

    def test_create_pr_raises_on_http_error_output(self):
        with fake_home():
            d, calls = self.driver_and_gh(create_rc=1, create_stdout="HTTP 422: Validation Failed")
            with self.assertRaises(RuntimeError):
                d.create_pr("abc123def")
            self.assertNotIn("pr", d.s)

    def test_ensure_pr_propagates_unparseable_create(self):
        with fake_home():
            d, calls = self.driver_and_gh(list_stdout="", create_rc=0, create_stdout="garbage")
            with self.assertRaises(RuntimeError):
                d.ensure_pr("abc123def")
            self.assertNotIn("pr", d.s)


class EnsurePrNumberParse(unittest.TestCase):   # cmdemo1-system#922: pr_number now parses a PR URL as well as a plain number
    def test_plain_number_and_whitespace(self):
        self.assertEqual(L.pr_number("42"), 42)
        self.assertEqual(L.pr_number(" 42 "), 42)

    def test_url_without_trailing_slash(self):
        self.assertEqual(L.pr_number("https://github.com/x/y/pull/123"), 123)

    def test_url_with_trailing_slash(self):
        self.assertEqual(L.pr_number("https://github.com/x/y/pull/123/"), 123)

    def test_non_numeric_is_none(self):
        for bad in ("", "not a number", "HTTP 404: Not Found", "42abc", None, "no open PR for that head"):
            self.assertIsNone(L.pr_number(bad))



class NoNewIssuesTests(unittest.TestCase):
    """Jeffrey, Dec 4 2026: no new work is generated for now. The driver files no follow-up issue (FOLLOWUP_MAX = 0) and no
    issue at all while new issues are off: off by default (FACTORY_ALLOW_NEW_ISSUES unset) and off while the NO_NEW_ISSUES
    file exists. Every test fails if any `gh issue create` (or any gh call) is made."""

    FOLLOWUPS = [{"title": "Refactor: one status value object", "body": "the smell"}, {"title": "Refactor: second", "body": "b"}]

    def creates(self, calls): return [c for c in calls if c.args[:2] == ["issue", "create"]]

    def test_followups_are_listed_never_filed(self):
        self.assertEqual(L.FOLLOWUP_MAX, 0)
        with fake_home():
            d, gh = driver_with_gh({}, repo="cmdemo1-system", issue=1)
            d.file_followups(self.FOLLOWUPS)
            self.assertEqual(gh.calls, [])   # no lookup, no create
            self.assertEqual(d.s["followups_listed"], ["Refactor: one status value object", "Refactor: second"])
            self.assertNotIn("followups", d.s)

    def test_followups_are_not_filed_even_when_new_issues_are_allowed(self):
        with fake_home(), mock.patch.dict(os.environ, {"FACTORY_ALLOW_NEW_ISSUES": "1"}):
            self.assertFalse(L.new_issues_blocked())
            d, gh = driver_with_gh({('issue', 'create'): (0, "https://github.com/x/y/issues/7\n"), ('api',): "[]"}, repo="cmdemo1-system", issue=1)
            d.file_followups(self.FOLLOWUPS)
            self.assertEqual(self.creates(gh.calls), [])

    def test_new_followups_returns_nothing_for_a_zero_limit(self):
        self.assertEqual(L.new_followups(self.FOLLOWUPS, []), [])
        self.assertEqual(len(L.new_followups(self.FOLLOWUPS, [], limit=1)), 1)

    def test_ensure_issue_is_off_by_default(self):
        env = {k: v for k, v in os.environ.items() if k != "FACTORY_ALLOW_NEW_ISSUES"}
        with fake_home(), mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(L.new_issues_blocked())
            d, gh = driver_with_gh({('issue', 'create'): (0, "https://github.com/x/y/issues/7\n")}, repo="cmdemo1-system", issue=1)
            self.assertIsNone(d.ensure_issue("Fix forward: x is red", "b", "fix-forward", assignee=L.BOT))
            self.assertEqual(gh.calls, [])

    def test_ensure_issue_respects_the_no_new_issues_file(self):
        with fake_home(), tempfile.NamedTemporaryFile() as flag, \
                mock.patch.dict(os.environ, {"FACTORY_ALLOW_NEW_ISSUES": "1", "FACTORY_NO_NEW_ISSUES_FILE": flag.name}):
            self.assertTrue(L.new_issues_blocked())
            d, gh = driver_with_gh({('issue', 'create'): (0, "https://github.com/x/y/issues/7\n")}, repo="cmdemo1-system", issue=1)
            self.assertIsNone(d.ensure_issue("A title", "b", "enhancement"))
            self.assertEqual(gh.calls, [])

    def test_ensure_issue_still_files_when_explicitly_allowed_and_no_flag(self):
        with fake_home():
            self.assertFalse(L.new_issues_blocked())
            d, gh = driver_with_gh({('api',): "[]", ('issue', 'create'): (0, "https://github.com/x/y/issues/7\n")}, repo="cmdemo1-system", issue=1)
            self.assertEqual(d.ensure_issue("A title", "b", "enhancement"), "7")
            self.assertEqual(len(self.creates(gh.calls)), 1)
